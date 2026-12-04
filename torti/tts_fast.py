"""Chatterbox's speech-token loop as one CUDA graph per token (runs in .venv-tts, see tts_worker).

Upstream runs the 30-layer Llama through HuggingFace for every token: hundreds of tiny GPU kernels,
each launched from Python, with a KV cache that grows by concatenation. That spent about 37 ms per
token on an RTX 4070 SUPER although the math takes a few ms: the CPU, not the GPU, was the limit, so
a busy CPU (a build the worker runs, a game) also slowed the voice down.

Here the one-token step is written against the same weights with a fixed-size KV cache, recorded
once as a CUDA graph and replayed per token: one launch instead of hundreds. The prompt pass, the
sampling and the hallucination guard (AlignmentStreamAnalyzer, which reads three attention heads)
stay as upstream, so the tokens are drawn from the same distribution.
"""

from __future__ import annotations

import torch
import torch.nn.functional as F

MAX_LEN = 1024  # prompt (~50-200) + speech tokens (25 per second): over 30 s per sentence


def _rotate_half(x: torch.Tensor) -> torch.Tensor:
    half = x.shape[-1] // 2
    return torch.cat((-x[..., half:], x[..., :half]), dim=-1)


class GraphDecoder:
    """Static buffers + the captured one-token step for a T3 model (batch 2: conditional + CFG)."""

    def __init__(self, t3, watched: list[tuple[int, int]], max_len: int = MAX_LEN) -> None:
        self.t3, self.tfmr, self.max_len = t3, t3.tfmr, max_len
        cfg = self.tfmr.config
        self.n_layers, self.n_heads, self.head_dim = cfg.num_hidden_layers, cfg.num_attention_heads, cfg.head_dim
        assert cfg.num_key_value_heads == self.n_heads, "grouped KV heads not handled"
        p = next(self.tfmr.parameters())
        dev, dt = p.device, p.dtype
        shape = (self.n_layers, 2, self.n_heads, max_len, self.head_dim)
        self.k = torch.zeros(shape, device=dev, dtype=dt)
        self.v = torch.zeros(shape, device=dev, dtype=dt)
        positions = torch.arange(max_len, device=dev)
        cos, sin = self.tfmr.rotary_emb(self.k[0, :1, 0], positions[None])  # same RoPE (llama3 scaling)
        self.cos, self.sin = cos[0], sin[0]  # (max_len, head_dim)
        self.positions = positions
        self.watched = {layer: (slot, head) for slot, (layer, head) in enumerate(watched)}
        self.scaling = self.head_dim ** -0.5
        # graph inputs / outputs (updated in place)
        self.x = torch.zeros(2, 1, cfg.hidden_size, device=dev, dtype=dt)
        self.pos = torch.zeros(1, dtype=torch.long, device=dev)
        self.logits = torch.zeros(2, self.t3.speech_head.out_features, device=dev, dtype=dt)
        self.rows = torch.zeros(len(watched), max_len, device=dev, dtype=torch.float32)
        self.graph: torch.cuda.CUDAGraph | None = None

    # ---------------------------------------------------------------- one token
    def _step(self) -> None:
        H, D = self.n_heads, self.head_dim
        cos = self.cos.index_select(0, self.pos).view(1, 1, 1, D)
        sin = self.sin.index_select(0, self.pos).view(1, 1, 1, D)
        visible = self.positions <= self.pos  # (max_len,)
        mask = torch.zeros(self.max_len, device=self.x.device, dtype=self.x.dtype).masked_fill(
            ~visible, float("-inf")).view(1, 1, 1, -1)
        h = self.x
        for li, layer in enumerate(self.tfmr.layers):
            attn = layer.self_attn
            y = layer.input_layernorm(h)
            q = attn.q_proj(y).view(2, 1, H, D).transpose(1, 2)  # (2, H, 1, D)
            k = attn.k_proj(y).view(2, 1, H, D).transpose(1, 2)
            v = attn.v_proj(y).view(2, 1, H, D).transpose(1, 2)
            q = q * cos + _rotate_half(q) * sin
            k = k * cos + _rotate_half(k) * sin
            self.k[li].index_copy_(2, self.pos, k)
            self.v[li].index_copy_(2, self.pos, v)
            if li in self.watched:  # eager, as upstream, because the guard reads these weights
                slot, head = self.watched[li]
                w = torch.matmul(q, self.k[li].transpose(2, 3)) * self.scaling + mask
                w = F.softmax(w, dim=-1, dtype=torch.float32).to(q.dtype)
                o = torch.matmul(w, self.v[li])
                self.rows[slot].copy_(w[0, head, 0])
            else:
                o = F.scaled_dot_product_attention(q, self.k[li], self.v[li], attn_mask=mask)
            o = o.transpose(1, 2).reshape(2, 1, H * D)
            h = h + attn.o_proj(o)
            h = h + layer.mlp(layer.post_attention_layernorm(h))
        h = self.tfmr.norm(h)
        self.logits.copy_(self.t3.speech_head(h)[:, -1, :])

    def capture(self) -> None:
        """Record the step once (after a few warm-up runs on a side stream, as CUDA graphs need)."""
        stream = torch.cuda.Stream()
        stream.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(stream), torch.inference_mode():
            for _ in range(3):
                self._step()
        torch.cuda.current_stream().wait_stream(stream)
        self.graph = torch.cuda.CUDAGraph()
        with torch.inference_mode(), torch.cuda.graph(self.graph):
            self._step()

    def run(self, x: torch.Tensor, pos: int) -> torch.Tensor:
        self.x.copy_(x)
        self.pos.fill_(pos)
        if self.graph is None:
            self._step()
        else:
            self.graph.replay()
        return self.logits

    def load_prefix(self, past, length: int) -> None:
        """Copy the prompt pass's KV cache (HuggingFace DynamicCache) into the fixed buffers."""
        for li in range(self.n_layers):
            layer = past.layers[li]
            self.k[li, :, :, :length].copy_(layer.keys[:, :, :length])
            self.v[li, :, :, :length].copy_(layer.values[:, :, :length])


class GraphEstimator:
    """The vocoder's flow-matching network (S3Gen) runs 10 times per sentence. Eager, each run spent
    about 60 ms launching kernels for about 20 ms of GPU work, whatever the sentence length.

    Recording a graph per sentence costs about 230 ms, more than it saves, so graphs are kept per
    length bucket: the input is padded on the right with mask 0 up to a multiple of ``BUCKET``
    frames. Measured: the real frames come out the same as unpadded (differences ~1e-4, the size of
    float rounding between kernel choices). All buckets share one memory pool since only one graph
    runs at a time; inputs and outputs live outside it."""

    BUCKET = 64

    def __init__(self, estimator, max_len: int = 1600) -> None:
        self.forward_eager = estimator.forward
        self.max_len = max_len
        self.graphs: dict[int, tuple[torch.cuda.CUDAGraph, dict, torch.Tensor]] = {}
        self.pool = None
        self.failed = False

    def bucket(self, frames: int) -> int:
        return -(-frames // self.BUCKET) * self.BUCKET

    def __call__(self, x, mask, mu, t, spks=None, cond=None, r=None):
        T = x.shape[-1]
        L = self.bucket(T)
        if self.failed or r is not None or spks is None or cond is None or L > self.max_len:
            return self.forward_eager(x=x, mask=mask, mu=mu, t=t, spks=spks, cond=cond, r=r)
        entry = self.graphs.get(L) or self.capture(L, x.shape[0], x.dtype, x.device)
        if entry is None:
            return self.forward_eager(x=x, mask=mask, mu=mu, t=t, spks=spks, cond=cond, r=r)
        graph, buf, out = entry
        for name, v in (("x", x), ("mask", mask), ("mu", mu), ("cond", cond)):
            buf[name][..., :T].copy_(v)
            buf[name][..., T:].zero_()
        buf["t"].copy_(t)
        buf["spks"].copy_(spks)
        graph.replay()
        return out[..., :T]

    def capture(self, L: int, batch: int = 2, dtype=torch.float32, device="cuda"):
        """Record the network for inputs of ``L`` frames (also used at load to pre-record)."""
        z = lambda *shape: torch.zeros(*shape, device=device, dtype=dtype)  # noqa: E731
        buf = {"x": z(batch, 80, L), "mask": z(batch, 1, L) + 1, "mu": z(batch, 80, L), "t": z(batch),
               "spks": z(batch, 80), "cond": z(batch, 80, L)}
        try:
            stream = torch.cuda.Stream()
            stream.wait_stream(torch.cuda.current_stream())
            with torch.cuda.stream(stream):
                self.forward_eager(**buf)
            torch.cuda.current_stream().wait_stream(stream)
            if self.pool is None:
                self.pool = torch.cuda.graph_pool_handle()
            graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(graph, pool=self.pool):
                out = self.forward_eager(**buf)
        except Exception:  # noqa: BLE001 - something in the network can't be recorded: stay eager
            self.failed = True
            return None
        self.graphs[L] = (graph, buf, out)
        return self.graphs[L]


def install(model, cancel=None, cancelled: type[Exception] = RuntimeError) -> GraphDecoder | None:
    """Replace ``model.t3.inference`` with the graph version. None (upstream kept) without CUDA.
    ``cancel``: threading.Event checked every token; when set, ``cancelled`` is raised (barge-in)."""
    if not torch.cuda.is_available():
        return None
    from chatterbox.models.t3.inference.alignment_stream_analyzer import LLAMA_ALIGNED_HEADS, AlignmentStreamAnalyzer
    from chatterbox.models.t3.inference.t3_hf_backend import T3HuggingfaceBackend
    from chatterbox.models.t3.t3 import _ensure_BOT_EOT
    from transformers.generation.logits_process import (
        MinPLogitsWarper, RepetitionPenaltyLogitsProcessor, TopPLogitsWarper)

    t3 = model.t3
    dec = GraphDecoder(t3, list(LLAMA_ALIGNED_HEADS))
    with torch.inference_mode():
        dec.capture()
    backend = T3HuggingfaceBackend(config=t3.cfg, llama=t3.tfmr, speech_enc=t3.speech_emb,
                                   speech_head=t3.speech_head, alignment_stream_analyzer=None)
    upstream = t3.inference

    @torch.inference_mode()
    def inference(*, t3_cond, text_tokens, max_new_tokens=1000, temperature=0.8, top_p=0.95, min_p=0.05,
                  repetition_penalty=1.2, cfg_weight=0.5, **_unused):
        _ensure_BOT_EOT(text_tokens, t3.hp)
        text_tokens = torch.atleast_2d(text_tokens).to(dtype=torch.long, device=t3.device)
        start = t3.hp.start_speech_token * torch.ones_like(text_tokens[:, :1])
        embeds, len_cond = t3.prepare_input_embeds(t3_cond=t3_cond, text_tokens=text_tokens,
                                                   speech_tokens=start, cfg_weight=cfg_weight)
        analyzer = AlignmentStreamAnalyzer(t3.tfmr, None, text_tokens_slice=(len_cond, len_cond + text_tokens.size(-1)),
                                           alignment_layer_idx=9, eos_idx=t3.hp.stop_speech_token)
        device = embeds.device
        bos = torch.tensor([[t3.hp.start_speech_token]], dtype=torch.long, device=device)
        bos_embed = t3.speech_emb(bos) + t3.speech_pos_emb.get_fixed_embedding(0)
        inputs = torch.cat([embeds, torch.cat([bos_embed, bos_embed])], dim=1)
        prefix = inputs.size(1)
        room = dec.max_len - prefix - 1
        budget = min(max_new_tokens, room, getattr(t3, "token_budget", None) or max_new_tokens)
        if room < 8:  # absurdly long text: let upstream deal with it
            return upstream(t3_cond=t3_cond, text_tokens=text_tokens, max_new_tokens=max_new_tokens,
                            temperature=temperature, top_p=top_p, min_p=min_p,
                            repetition_penalty=repetition_penalty, cfg_weight=cfg_weight)

        out = backend(inputs_embeds=inputs, past_key_values=None, use_cache=True, output_attentions=True,
                      output_hidden_states=True, return_dict=True)  # prompt pass, as upstream (hooks fill the guard)
        dec.load_prefix(out.past_key_values, prefix)
        logits_step = out.logits[:, -1, :]

        rep = RepetitionPenaltyLogitsProcessor(penalty=float(repetition_penalty))
        min_p_warper = MinPLogitsWarper(min_p=min_p)
        top_p_warper = TopPLogitsWarper(top_p=top_p) if top_p < 1.0 else None  # 1.0 removes nothing
        cfg = torch.as_tensor(cfg_weight, device=device, dtype=logits_step.dtype)
        generated = bos.clone()
        predicted = []
        last = int(bos[0, 0])
        text_end = len_cond + text_tokens.size(-1)
        for i in range(budget):
            if cancel is not None and cancel.is_set():
                raise cancelled
            cond, uncond = logits_step[0:1, :], logits_step[1:2, :]
            logits = cond + cfg * (cond - uncond)
            if i > 0:  # step 0 uses the prompt pass's attention, caught by the hooks
                rows = dec.rows[:, :text_end].cpu()
                analyzer.last_aligned_attns = [rows[s:s + 1] for s in range(rows.size(0))]
            logits = analyzer.step(logits, next_token=last)
            ids = generated[:1]
            logits = rep(ids, logits)
            if temperature != 1.0:
                logits = logits / temperature
            logits = min_p_warper(ids, logits)
            if top_p_warper is not None:
                logits = top_p_warper(ids, logits)
            token = torch.multinomial(torch.softmax(logits, dim=-1), num_samples=1)
            predicted.append(token)
            generated = torch.cat([generated, token], dim=1)
            last = int(token)
            if last == t3.hp.stop_speech_token:
                break
            emb = t3.speech_emb(token) + t3.speech_pos_emb.get_fixed_embedding(i + 1)
            logits_step = dec.run(torch.cat([emb, emb]), prefix + i)
        return torch.cat(predicted, dim=1)

    t3.inference = inference
    _mask_without_sync()
    flow = model.s3gen.flow.decoder  # CausalConditionalCFM
    flow.estimator.forward = GraphEstimator(flow.estimator)
    prewarm(model)
    return dec


def prewarm(model) -> None:
    """Pre-record the vocoder lengths of everyday sentences (voice prompt + up to ~10 s) for the
    current voice, so no sentence stalls on a recording later. Call again after changing the voice."""
    est = model.s3gen.flow.decoder.estimator.forward
    if not isinstance(est, GraphEstimator):
        return
    try:
        prompt = model.conds.gen["prompt_feat"].shape[1]
    except (AttributeError, KeyError, TypeError):
        return
    p = next(model.s3gen.parameters())
    with torch.inference_mode():
        for L in range(est.bucket(prompt + 16), est.bucket(prompt + 2 * 250) + 1, est.BUCKET):
            if L not in est.graphs:
                est.capture(L, 2, p.dtype, p.device)


def _mask_without_sync() -> None:
    """The decoder's attention-mask helper asks the GPU "is any row empty?" (``.item()``) only to log
    a warning before fixing such rows, and a CUDA graph can't record that question. Same mask,
    fixed without asking."""
    from chatterbox.models.s3gen import decoder as dec_mod
    from chatterbox.models.s3gen.utils import mask as mask_mod

    original = mask_mod.add_optional_chunk_mask

    def chunk_mask(xs, masks, use_dynamic_chunk, use_dynamic_left_chunk, decoding_chunk_size,
                   static_chunk_size, num_decoding_left_chunks, enable_full_context=True):
        if use_dynamic_chunk:
            return original(xs, masks, use_dynamic_chunk, use_dynamic_left_chunk, decoding_chunk_size,
                            static_chunk_size, num_decoding_left_chunks, enable_full_context)
        if static_chunk_size > 0:
            chunk = mask_mod.subsequent_chunk_mask(xs.size(1), static_chunk_size, num_decoding_left_chunks,
                                                   xs.device).unsqueeze(0)
            masks = masks & chunk
        return masks | (masks.sum(dim=-1) == 0).unsqueeze(-1)  # empty rows -> all True, as upstream

    dec_mod.add_optional_chunk_mask = chunk_mask
