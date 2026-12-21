import base64
import json
import re

_PAT = re.compile(r"""'s|'t|'re|'ve|'m|'ll|'d| ?[^\W\d_]+| ?\d+| ?[^\s\w]+|\s+(?!\S)|\s+""")


class GPT2BPE:
    def __init__(self, bpe_json_path: str):
        with open(bpe_json_path, "r") as f:
            raw_list = json.load(f)
        self.id_to_bytes = [base64.b64decode(x) for x in raw_list]
        self.ranks = {b: i for i, b in enumerate(self.id_to_bytes)}
        self.eos_id = 50256

    def _bpe_bytes(self, piece: bytes) -> list[int]:
        if piece in self.ranks:
            return [self.ranks[piece]]
        parts = [bytes([b]) for b in piece]
        while len(parts) > 1:
            best_rank = None
            best_idx = -1
            for i in range(len(parts) - 1):
                merged = parts[i] + parts[i + 1]
                r = self.ranks.get(merged)
                if r is not None and (best_rank is None or r < best_rank):
                    best_rank = r
                    best_idx = i
            if best_idx < 0:
                break
            parts[best_idx : best_idx + 2] = [parts[best_idx] + parts[best_idx + 1]]
        return [self.ranks[p] for p in parts]

    def encode(self, text: str) -> list[int]:
        ids = []
        for match in _PAT.findall(text):
            ids.extend(self._bpe_bytes(match.encode("utf-8")))
        return ids

    def decode(self, ids: list[int]) -> str:
        raw = b"".join(self.id_to_bytes[i] for i in ids if 0 <= i < len(self.id_to_bytes))
        return raw.decode("utf-8", errors="replace")
