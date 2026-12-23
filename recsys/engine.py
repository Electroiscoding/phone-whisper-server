import os
import json
import urllib.request
import hashlib
import numpy as np

try:
    import torch
    HAVE_TORCH = True
except ImportError:
    torch = None
    HAVE_TORCH = False

NC, NS, PER_DAY, DAYS, POOL = 5, 6, 100, 60, 14
CAT_NAMES = ["Tech", "Business", "Arts", "Entertainment", "Sports"]

_rng = np.random.default_rng(0)
KW = [[s.split(",") for s in c] for c in [
 ["graphics cards,chip fabrication,benchmarks,transistors,wafer yields,overclocking",
  "python,rust,compilers,debugging,open source,APIs",
  "AI models,neural networks,chatbots,training data,fine-tuning,inference costs",
  "smartphones,battery life,camera sensors,foldables,iOS,Android updates",
  "cybersecurity,data breaches,passwords,encryption,phishing,zero-days",
  "robots,drones,3D printing,self-driving cars,electric scooters,smart homes"],
 ["startups,seed funding,venture capital,pitch decks,founders,unicorns",
  "stock market,earnings,interest rates,inflation,index funds,bonds",
  "marketing,branding,SEO,growth hacking,ad campaigns,influencers",
  "real estate,mortgages,rental yields,housing market,property flipping,landlords",
  "remote work,productivity,leadership,hiring,burnout,management",
  "crypto,bitcoin,blockchain,wallets,DeFi,token launches"],
 ["oil painting,watercolor,gallery openings,sculpture,art auctions,museums",
  "poetry,novels,book clubs,literary prizes,writing prompts,bestsellers",
  "classical music,jazz,opera,orchestras,vinyl records,live concerts",
  "street photography,film cameras,portraits,darkroom,photo essays,lenses",
  "architecture,interior design,ceramics,textiles,calligraphy,craft fairs",
  "theatre,ballet,contemporary dance,stage design,playwrights,improv"],
 ["blockbuster movies,box office,film trailers,sequels,directors,oscars",
  "streaming series,season finales,binge watching,plot twists,showrunners,spoilers",
  "pop music,album drops,world tours,music videos,charts,collaborations",
  "video games,speedruns,esports,indie games,console launches,game mods",
  "stand-up comedy,memes,sketches,viral videos,pranks,podcasts",
  "celebrity news,red carpet,fan theories,anime,K-pop,reality shows"],
 ["football,transfer window,premier league,goals,managers,derbies",
  "basketball,NBA playoffs,three-pointers,draft picks,dunks,coaching",
  "cricket,IPL,test matches,bowling,batting records,world cup",
  "running,marathons,strength training,calisthenics,cycling,recovery",
  "tennis,grand slams,serve technique,rankings,clay courts,rivalries",
  "formula one,pit stops,qualifying,motorbikes,rally,lap records"]]]

TPL = [
    "{a} and {b}: what {c} changes",
    "Why everyone is talking about {a}",
    "My honest take on {a}, {b} and {c}",
    "{a}, {b}, {c}: a quick breakdown",
    "Behind the scenes of {a} with {b}",
    "Top 5 things to know about {a} and {c}"
]

NI = PER_DAY * DAYS
_cat = _rng.choice(NC, NI, p=[.25, .2, .15, .25, .15])
_sub = _rng.integers(0, NS, NI)
_qual = _rng.lognormal(0, .6, NI)

def _generate_post(c, s):
    w = list(_rng.choice(KW[c][s], 5, replace=False))
    if _rng.random() < .15:
        w[0] = _rng.choice(KW[c][_rng.integers(NS)])
    if _rng.random() < .05:
        w[1] = _rng.choice(KW[_rng.integers(NC)][_rng.integers(NS)])
    return _rng.choice(TPL).format(a=w[0], b=w[1], c=w[2]) + f" Covers {w[3]} and {w[4]} in detail."

TEXTS = [_generate_post(c, s) for c, s in zip(_cat, _sub)]

def _relu(x):
    return np.maximum(x, 0.0)

def _l2_norm(x):
    norm = np.linalg.norm(x, axis=-1, keepdims=True)
    return x / np.maximum(norm, 1e-12)

_TEXT_EMB_CACHE = {}
_MAX_CACHE_SIZE = 10000

def _compute_projection_embedding(text: str, dim: int = 384) -> np.ndarray:
    vec = np.zeros(dim, dtype=np.float32)
    words = text.lower().split()
    if not words:
        return vec
    for pos, w in enumerate(words):
        h = int(hashlib.md5(w.encode("utf-8")).hexdigest()[:8], 16)
        idx1 = h % dim
        idx2 = (h >> 9) % dim
        sign = 1.0 if (h & 1) else -1.0
        pos_weight = 1.0 / (1.0 + 0.05 * pos)
        vec[idx1] += sign * pos_weight
        vec[idx2] += (sign * 0.5) * pos_weight
    norm = np.linalg.norm(vec)
    if norm > 1e-12:
        vec /= norm
    return vec

class RecsysEngine:
    def __init__(self, data_dir=None):
        if data_dir is None:
            data_dir = os.path.dirname(__file__)

        npz_path = os.path.join(data_dir, "weights.npz")
        if os.path.exists(npz_path):
            w = np.load(npz_path)
            self.it_w0 = w["it_w0"]
            self.it_b0 = w["it_b0"]
            self.it_w2 = w["it_w2"]
            self.it_b2 = w["it_b2"]
            self.ut_w0 = w["ut_w0"]
            self.ut_b0 = w["ut_b0"]
            self.ut_w2 = w["ut_w2"]
            self.ut_b2 = w["ut_b2"]
            self.F = w["F"]
        elif HAVE_TORCH:
            data_path = os.path.join(data_dir, "data.pt")
            item_path = os.path.join(data_dir, "item_tower.pt")
            user_path = os.path.join(data_dir, "user_tower.pt")
            data = torch.load(data_path, map_location="cpu", weights_only=False)
            self.F = data["F"].detach().cpu().numpy()
            it_sd = torch.load(item_path, map_location="cpu", weights_only=True)
            ut_sd = torch.load(user_path, map_location="cpu", weights_only=True)
            self.it_w0 = it_sd["net.0.weight"].detach().cpu().numpy()
            self.it_b0 = it_sd["net.0.bias"].detach().cpu().numpy()
            self.it_w2 = it_sd["net.2.weight"].detach().cpu().numpy()
            self.it_b2 = it_sd["net.2.bias"].detach().cpu().numpy()
            self.ut_w0 = ut_sd["net.0.weight"].detach().cpu().numpy()
            self.ut_b0 = ut_sd["net.0.bias"].detach().cpu().numpy()
            self.ut_w2 = ut_sd["net.2.weight"].detach().cpu().numpy()
            self.ut_b2 = ut_sd["net.2.bias"].detach().cpu().numpy()
        else:
            raise FileNotFoundError(f"Neither weights.npz nor PyTorch weights found in {data_dir}")

        self.IV = self.forward_item(self.F)
        self.cat_array = self.F[:, :5].argmax(1)
        self.day_array = np.arange(len(self.F)) // PER_DAY
        self.embedder = None

        self.frostbite_model = None
        self.frostbite_np = None
        self.frostbite_ckpt = None
        fb_npz = os.path.join(data_dir, "frostbite_nextgen_np.npz")
        fb_path = os.path.join(data_dir, "frostbite_nextgen.pt")
        if os.path.exists(fb_npz):
            try:
                import json as _json
                npz = np.load(fb_npz, allow_pickle=False)
                meta = _json.loads(str(npz["meta_json"]))
                self.frostbite_np = {k: npz[k].astype(np.float32) for k in npz.files if k not in ("meta_json", "scaler_mean", "scaler_scale", "tfidf_idf")}
                self.frostbite_ckpt = {
                    "tfidf_dim": meta["tfidf_dim"],
                    "tab_dim": meta["tab_dim"],
                    "feature_columns": meta["feature_columns"],
                    "author_stats": meta["author_stats"],
                    "tfidf_vocabulary": meta["tfidf_vocabulary"],
                    "scaler_mean": npz["scaler_mean"],
                    "scaler_scale": npz["scaler_scale"],
                    "tfidf_idf": npz["tfidf_idf"],
                }
            except Exception as exc:
                print(f"[Frostbite] Failed to load frostbite_nextgen_np.npz: {exc}")
        if self.frostbite_np is None and HAVE_TORCH and os.path.exists(fb_path):
            try:
                ckpt = torch.load(fb_path, map_location="cpu", weights_only=False)
                nn = torch.nn
                class _FrostbiteRanker(nn.Module):
                    def __init__(self, tfidf_dim, tab_dim):
                        super().__init__()
                        self.text_head = nn.Linear(tfidf_dim, 1)
                        self.tab_net = nn.Sequential(
                            nn.Linear(tab_dim, 64),
                            nn.LayerNorm(64),
                            nn.SiLU(),
                            nn.Linear(64, 32),
                            nn.LayerNorm(32),
                            nn.SiLU(),
                            nn.Linear(32, 1),
                        )
                        self.register_buffer("w_text", torch.tensor(0.60))
                        self.register_buffer("w_tab", torch.tensor(0.40))

                    def forward(self, x_tfidf, x_tab):
                        return (self.w_text * self.text_head(x_tfidf).squeeze(-1)
                                + self.w_tab * self.tab_net(x_tab).squeeze(-1))

                fb_m = _FrostbiteRanker(ckpt["tfidf_dim"], ckpt["tab_dim"])
                fb_m.load_state_dict(ckpt["model_state_dict"])
                fb_m.eval()
                self.frostbite_model = fb_m
                self.frostbite_ckpt = ckpt
            except Exception as exc:
                print(f"[Frostbite] Failed to load frostbite_nextgen.pt: {exc}")

    def _score_frostbite(self, posts):
        import re, math, datetime
        ckpt = self.frostbite_ckpt
        vocab = ckpt["tfidf_vocabulary"]
        idf = np.asarray(ckpt["tfidf_idf"], dtype=np.float32)
        n_docs = len(posts)
        X_tfidf = np.zeros((n_docs, ckpt["tfidf_dim"]), dtype=np.float32)
        token_re = re.compile(r"(?u)\b\w\w+\b")

        for i, p in enumerate(posts):
            txt = str(p.get("text", "") or "").lower()
            words = token_re.findall(txt)
            ngrams = words + [f"{words[j]} {words[j+1]}" for j in range(len(words) - 1)]
            counts = {}
            for g in ngrams:
                idx = vocab.get(g)
                if idx is not None:
                    counts[idx] = counts.get(idx, 0) + 1
            if counts:
                for idx, cnt in counts.items():
                    X_tfidf[i, idx] = (1.0 + math.log(cnt)) * idf[idx]
                norm = float(np.linalg.norm(X_tfidf[i]))
                if norm > 1e-12:
                    X_tfidf[i] /= norm

        if self.frostbite_np is not None:
            w = self.frostbite_np
            text_scores = (X_tfidf @ w["text_head_weight"].T + w["text_head_bias"]).squeeze(-1)
        else:
            with torch.no_grad():
                text_scores = self.frostbite_model.text_head(torch.from_numpy(X_tfidf)).squeeze(-1).numpy()

        author_stats = ckpt.get("author_stats", {})
        gm = float(author_stats.get("__global_mean__", 0.5))
        cols = ckpt["feature_columns"]
        X_tab = np.zeros((n_docs, len(cols)), dtype=np.float32)
        col_idx = {c: j for j, c in enumerate(cols)}

        for i, p in enumerate(posts):
            raw = str(p.get("text", "") or "")
            w_list = raw.split()
            tlen = len(raw)
            wcnt = len(w_list)
            cat_l = str(p.get("category", "vague") or "vague").strip().lower()
            if cat_l == "tech":
                cat_l = "technology"
            elif cat_l == "arts":
                cat_l = "arts & culture"
            email = str(p.get("author", "") or "").strip().lower()
            ast = author_stats.get(email, {})
            ts_ms = float(p.get("timestamp") or 0)
            hour = datetime.datetime.utcfromtimestamp(ts_ms / 1000.0).hour if ts_ms > 0 else 12
            dow = datetime.datetime.utcfromtimestamp(ts_ms / 1000.0).weekday() if ts_ms > 0 else 0
            upper = sum(1 for c in raw if c.isupper())
            digits = sum(1 for c in raw if c.isdigit())
            non_ascii = sum(1 for c in raw if ord(c) > 127)
            letters = sum(1 for c in raw if c.isalpha())
            g_pen = 0.35 if (letters >= 12 and (upper / max(1, letters)) > 0.65) else 0.0
            has_art = float(bool(p.get("hasArtifact") or "```" in raw))
            is_vid = float(bool(p.get("isVideo") or p.get("mediaType") == "video"))
            meta_sc = float(p.get("metadataScore") or 0.60)

            vals = {
                "text_len": tlen,
                "log_text_len": math.log1p(tlen),
                "word_count": wcnt,
                "unique_word_ratio": len(set(w.lower() for w in w_list)) / max(1, wcnt),
                "avg_word_len": tlen / max(1, wcnt),
                "line_count": raw.count("\n") + 1,
                "sentence_count": len(re.findall(r"[.!?]+", raw)) + 1,
                "has_code": float("```" in raw),
                "has_url": float(bool(re.search(r"https?://", raw))),
                "has_heading": float(bool(re.search(r"(?m)^#{1,3}\s", raw))),
                "has_bullets": float(bool(re.search(r"(?m)^\s*[-*•]\s", raw))),
                "mention_count": len(re.findall(r"@\w+", raw)),
                "hashtag_count": len(re.findall(r"#\w+", raw)),
                "question_marks": raw.count("?"),
                "exclam_marks": raw.count("!"),
                "upper_ratio": upper / max(1, tlen),
                "digit_ratio": digits / max(1, tlen),
                "non_ascii_ratio": non_ascii / max(1, tlen),
                "has_artifact": has_art,
                "is_video": is_vid,
                "grammar_penalty": g_pen,
                "metadata_score": meta_sc,
                "hour_sin": math.sin(2 * math.pi * hour / 24.0),
                "hour_cos": math.cos(2 * math.pi * hour / 24.0),
                "dow": float(dow),
                f"cat_{cat_l}": 1.0,
                "author_prior_eq": float(ast.get("mean_eq", gm)),
                "author_max_eq": float(ast.get("max_eq", gm)),
                "author_post_count": math.log1p(int(ast.get("count", 0))),
                "author_like_rate": float(ast.get("mean_likes", 0.0)),
                "author_dwell_rate": float(ast.get("mean_dwell", 0.0)),
                "oof_text_eq": float(text_scores[i]),
            }
            for k, v in vals.items():
                if k in col_idx:
                    X_tab[i, col_idx[k]] = float(v)

        mean = np.asarray(ckpt["scaler_mean"], dtype=np.float32)
        scale = np.asarray(ckpt["scaler_scale"], dtype=np.float32)
        X_tab = (X_tab - mean) / np.where(scale == 0, 1.0, scale)

        if self.frostbite_np is not None:
            w = self.frostbite_np
            def _ln(x, gamma, beta, eps=1e-5):
                m = x.mean(axis=-1, keepdims=True)
                v = x.var(axis=-1, keepdims=True)
                return ((x - m) / np.sqrt(v + eps)) * gamma + beta
            def _silu(x):
                return x / (1.0 + np.exp(-np.clip(x, -60.0, 60.0)))
            h = _silu(_ln(X_tab @ w["tab_net_0_weight"].T + w["tab_net_0_bias"], w["tab_net_1_weight"], w["tab_net_1_bias"]))
            h = _silu(_ln(h @ w["tab_net_3_weight"].T + w["tab_net_3_bias"], w["tab_net_4_weight"], w["tab_net_4_bias"]))
            tab_out = (h @ w["tab_net_6_weight"].T + w["tab_net_6_bias"]).squeeze(-1)
            raw_pred = float(w["w_text"]) * text_scores + float(w["w_tab"]) * tab_out
            return raw_pred.tolist()

        with torch.no_grad():
            raw_pred = self.frostbite_model(torch.from_numpy(X_tfidf), torch.from_numpy(X_tab)).numpy()
        return raw_pred.tolist()

    def forward_item(self, x):
        h = _relu(x @ self.it_w0.T + self.it_b0)
        o = h @ self.it_w2.T + self.it_b2
        return _l2_norm(o)

    def forward_user(self, aff, hist, demo):
        if aff.ndim == 1:
            aff = aff[np.newaxis, :]
        if hist.ndim == 1:
            hist = hist[np.newaxis, :]
        if demo.ndim == 1:
            demo = demo[np.newaxis, :]
        x = np.concatenate([aff, hist, demo], axis=-1)
        h = _relu(x @ self.ut_w0.T + self.ut_b0)
        o = h @ self.ut_w2.T + self.ut_b2
        return _l2_norm(o)

    def _get_text_embeddings(self, texts):
        global _TEXT_EMB_CACHE
        if not texts:
            return np.zeros((0, 384), dtype=np.float32)

        results = []
        uncached_indices = []
        uncached_texts = []

        for i, t in enumerate(texts):
            clean_t = (t or "").strip()
            if clean_t in _TEXT_EMB_CACHE:
                results.append(_TEXT_EMB_CACHE[clean_t])
            else:
                results.append(None)
                uncached_indices.append(i)
                uncached_texts.append(clean_t)

        if uncached_indices:
            use_embedder = False
            if os.environ.get("USE_SENTENCE_TRANSFORMER") == "1":
                if self.embedder is not None:
                    use_embedder = True
                elif HAVE_TORCH:
                    try:
                        from sentence_transformers import SentenceTransformer
                        self.embedder = SentenceTransformer("all-MiniLM-L6-v2")
                        use_embedder = True
                    except Exception:
                        self.embedder = None

            if use_embedder:
                try:
                    embs = self.embedder.encode(uncached_texts, normalize_embeddings=True)
                    for idx, ct, emb in zip(uncached_indices, uncached_texts, embs):
                        v = np.array(emb, dtype=np.float32)
                        _TEXT_EMB_CACHE[ct] = v
                        results[idx] = v
                except Exception:
                    use_embedder = False

            if not use_embedder:
                for idx, ct in zip(uncached_indices, uncached_texts):
                    v = _compute_projection_embedding(ct, dim=384)
                    _TEXT_EMB_CACHE[ct] = v
                    results[idx] = v

            if len(_TEXT_EMB_CACHE) > _MAX_CACHE_SIZE:
                _TEXT_EMB_CACHE = dict(list(_TEXT_EMB_CACHE.items())[_MAX_CACHE_SIZE // 2:])

        arr = np.array(results, dtype=np.float32)
        return _l2_norm(arr)

    def rank_posts(self, posts, aff, hist_ids=None, demo=None, top_k=None):
        if not posts:
            return []

        cat_map = {"tech": 0, "business": 1, "arts": 2, "entertainment": 3, "sports": 4}
        texts = [p.get("text", "") for p in posts]
        text_embs = self._get_text_embeddings(texts)

        cat_one_hot = np.zeros((len(posts), 5), dtype=np.float32)
        is_vague = []
        for i, p in enumerate(posts):
            c_val = p.get("category", p.get("category_id", ""))
            vague = False
            if isinstance(c_val, str):
                c_clean = c_val.lower().strip()
                if c_clean == "vague" or c_clean not in cat_map:
                    vague = True
                    c_idx = -1
                else:
                    c_idx = cat_map[c_clean]
            else:
                c_idx = int(c_val) if 0 <= int(c_val) < 5 else -1

            if c_idx >= 0 and not vague:
                cat_one_hot[i, c_idx] = 1.0
            else:
                vague = True
            is_vague.append(vague)

        item_feats = np.concatenate([cat_one_hot, text_embs], axis=-1)
        item_embs = self.forward_item(item_feats)

        aff_arr = np.array(aff, dtype=np.float32)
        demo_arr = np.array(demo or [0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        valid_hist = []
        if hist_ids:
            for hid in hist_ids:
                try:
                    idx_h = int(hid)
                    if 0 <= idx_h < self.F.shape[0]:
                        valid_hist.append(idx_h)
                except (TypeError, ValueError):
                    pass
        if valid_hist:
            h = self.F[valid_hist].mean(axis=0)
        else:
            h = np.zeros(self.F.shape[1], dtype=np.float32)

        u = self.forward_user(aff_arr, h, demo_arr)[0]
        raw_scores = (item_embs @ u).tolist()
        fb_norm_list = None
        aff_boost_list = None
        tw_score_list = None
        if self.frostbite_np is not None or self.frostbite_model is not None:
            fb_scores = self._score_frostbite(posts)
            cat_strengths = [
                float(aff_arr[0] + aff_arr[1] + aff_arr[2]),
                float(aff_arr[3] + aff_arr[4] + aff_arr[5]),
                float(aff_arr[6] + aff_arr[7] + aff_arr[8]),
                float(aff_arr[9] + aff_arr[10] + aff_arr[11]),
                float(aff_arr[12] + aff_arr[13] + aff_arr[14]),
            ]
            max_aff = max(cat_strengths) if max(cat_strengths) > 0 else 1.0
            blended = []
            fb_norm_list = []
            aff_boost_list = []
            tw_score_list = []
            for idx_p, (fb_s, tw_s) in enumerate(zip(fb_scores, raw_scores)):
                c_idx = int(np.argmax(cat_one_hot[idx_p])) if cat_one_hot[idx_p].sum() > 0 else -1
                aff_boost = (cat_strengths[c_idx] / max_aff) * 0.30 if c_idx >= 0 else 0.0
                fb_norm = float(np.tanh((fb_s - 0.55) * 1.15))
                blended.append(0.75 * fb_norm + aff_boost + 0.10 * float(tw_s))
                fb_norm_list.append(fb_norm)
                aff_boost_list.append(aff_boost)
                tw_score_list.append(float(tw_s))
            raw_scores = blended

        import time
        now_ts = time.time() * 1000.0

        WIRE_PREFIXES = ("REPORT:", "JUST IN:", "UPDATE:", "DEVELOPING:", "DISPATCH:", "BREAKING:", "ALERT:", "EXCLUSIVE:", "NEWS:", "WATCH:")
        text_sim = text_embs @ text_embs.T

        scored_items = []
        for i, (p, raw_s, vague) in enumerate(zip(posts, raw_scores, is_vague)):
            item = dict(p)
            text_str = item.get("text", "").strip()
            text_len = len(text_str)

            # Store pure raw cosine similarity bounded strictly in [-1.0, 1.0]
            raw_val = float(raw_s)
            item["raw_score"] = round(raw_val, 4)
            if fb_norm_list is not None:
                item["fb_norm"] = round(fb_norm_list[i], 4)
                item["aff_boost"] = round(aff_boost_list[i], 4)
                item["tw_score"] = round(tw_score_list[i], 4)
            item["cosine_similarity"] = round(raw_val, 4)
            item["_orig_idx"] = i

            # Detect news wire tags
            t_upper = text_str.upper()
            wire_tag = None
            for wp in WIRE_PREFIXES:
                if t_upper.startswith(wp):
                    wire_tag = wp
                    break
            item["wire_tag"] = wire_tag
            item["is_wire"] = bool(wire_tag)

            # 1. Total rejection of empty / whitespace strings
            if text_len == 0:
                item["score"] = -1.0
                item["category"] = "vague"
                item["is_vague"] = True
                scored_items.append(item)
                continue

            score = raw_val

            # 2. Penalty for vague / ultra-short posts (<8 chars)
            if vague or text_len < 8:
                score = score * 0.2 - 0.45
                item["category"] = "vague"
                item["is_vague"] = True

            # 3. Recency freshness decay if timestamp is present
            ts = item.get("timestamp")
            if ts and isinstance(ts, (int, float)) and ts > 0:
                age_hours = max(0.0, (now_ts - float(ts)) / 3600000.0)
                recency_penalty = min(0.20, age_hours * 0.0015)
                score -= recency_penalty

            if "text" in item and len(item["text"]) > 250:
                item["text"] = item["text"][:250] + "..."

            # Strictly bound score in [-1.0, 1.0]
            item["score"] = round(max(-1.0, min(1.0, score)), 4)
            scored_items.append(item)

        # 4. Pairwise Deduplication Check (eliminate identical clone news e.g. Ronaldo doublet)
        for i in range(len(scored_items)):
            if scored_items[i]["score"] <= -0.9:
                continue
            for j in range(i + 1, len(scored_items)):
                if scored_items[j]["score"] <= -0.9:
                    continue
                pair_sim = float(text_sim[i, j])
                if pair_sim > 0.50:
                    # j is a semantic near-duplicate of i
                    scored_items[j]["score"] = round(scored_items[j]["score"] - 0.50, 4)
                    scored_items[j]["is_duplicate"] = True

        # Sort candidate pool by base relevance
        scored_items.sort(key=lambda x: x["score"], reverse=True)

        # 5. Greedy Pattern-Aware & MMR Feed Interleaving
        # Prevents monotony, repetitive wire formats, and author clumping without killing valid news
        selected = []
        remaining = list(scored_items)

        while remaining:
            best_idx = 0
            best_eff = -1e9

            prev_1 = selected[-1] if len(selected) >= 1 else None
            prev_2 = selected[-2] if len(selected) >= 2 else None

            for idx, cand in enumerate(remaining):
                base_s = cand["score"]
                # Dead last items stay at the bottom
                if base_s <= -0.90:
                    eff = base_s
                else:
                    penalty = 0.0
                    auth = cand.get("author") or "anonymous"
                    cat = cand.get("category") or "vague"
                    wire_tag = cand.get("wire_tag")

                    # Author variety: max 2 in a row; if 2 already, defer
                    if prev_1 and (prev_1.get("author") or "anonymous") == auth:
                        if prev_2 and (prev_2.get("author") or "anonymous") == auth:
                            penalty += 0.40
                        else:
                            # If same author AND same category or wire, encourage variety
                            if prev_1.get("category") == cat and prev_1.get("is_wire") == cand.get("is_wire"):
                                penalty += 0.15

                    # Wire prefix monotony: do not place two "REPORT:" or two "JUST IN:" back-to-back
                    if prev_1 and wire_tag and prev_1.get("wire_tag") == wire_tag:
                        penalty += 0.12

                    # Category monopoly: max 2 consecutive of identical category
                    if prev_1 and prev_1.get("category") == cat and prev_2 and prev_2.get("category") == cat:
                        penalty += 0.20

                    # Semantic MMR with immediate predecessor
                    if prev_1 and "_orig_idx" in prev_1:
                        cand_orig = cand["_orig_idx"]
                        prev_orig = prev_1["_orig_idx"]
                        sim_prev = float(text_sim[cand_orig, prev_orig])
                        if sim_prev > 0.30:
                            penalty += 0.25 * sim_prev

                    eff = base_s - penalty

                if eff > best_eff:
                    best_eff = eff
                    best_idx = idx

            chosen = remaining.pop(best_idx)
            # Bound final displayed score strictly within [-1.0, 1.0]
            chosen["score"] = round(max(-1.0, min(1.0, chosen["score"])), 4)
            selected.append(chosen)

        for rank, item in enumerate(selected, 1):
            item["rank"] = rank
            item.pop("_orig_idx", None)

        if top_k is not None:
            selected = selected[:top_k]

        return selected

    def recommend(self, aff, hist_ids=None, demo=None, seen=None, today=59, n=10, fresh=0.01, div=0.05, eps=0.1, posts=None):
        if posts:
            ranked = self.rank_posts(posts, aff=aff, hist_ids=hist_ids, demo=demo, top_k=n)
            aff_sum = float(np.sum(np.array(aff, dtype=np.float32))) if aff is not None else 0.0
            status = "warm" if (len(hist_ids or []) >= 3 or aff_sum >= 3.0) else "cold"
            return {
                "status": "ok",
                "model": "frostbite-nextgen" if (self.frostbite_np is not None or self.frostbite_model is not None) else "two-tower",
                "version": "2.0" if (self.frostbite_np is not None or self.frostbite_model is not None) else "1.0",
                "user_status": status,
                "aff_sum": round(aff_sum, 4),
                "total_recs": len(ranked),
                "count": len(ranked),
                "posts": ranked,
                "items": ranked
            }

        if hist_ids is None:
            hist_ids = []
        if demo is None:
            demo = [0.0, 1.0, 0.0, 0.0]
        if seen is None:
            seen = []

        aff_arr = np.array(aff, dtype=np.float32)
        demo_arr = np.array(demo, dtype=np.float32)

        valid_hist = []
        if hist_ids:
            for hid in hist_ids:
                try:
                    idx_h = int(hid)
                    if 0 <= idx_h < self.F.shape[0]:
                        valid_hist.append(idx_h)
                except (TypeError, ValueError):
                    pass
        if valid_hist:
            h = self.F[valid_hist].mean(axis=0)
        else:
            h = np.zeros(self.F.shape[1], dtype=np.float32)

        u = self.forward_user(aff_arr, h, demo_arr)[0]

        ok = (self.day_array <= today) & (self.day_array >= today - POOL)
        if seen:
            for s in seen:
                if 0 <= s < len(ok):
                    ok[s] = False

        scores = (self.IV @ u - fresh * (today - self.day_array))
        scores[~ok] = -1e9
        k = min(200, int(ok.sum()))
        cand = np.argsort(scores)[-k:][::-1].tolist()

        out = []
        cnt = np.zeros(5, dtype=np.float32)

        for _ in range(n):
            if np.random.rand() < eps:
                pool = ok.copy()
                for o in out:
                    pool[o] = False
                valid = np.where(pool)[0]
                if len(valid) == 0:
                    break
                idx = int(np.random.choice(valid))
                out.append(idx)
                cnt[self.cat_array[idx]] += 1
                continue

            rem = [c for c in cand if c not in out]
            if not rem:
                break
            best = max(rem, key=lambda c: scores[c] - div * cnt[self.cat_array[c]])
            out.append(best)
            cnt[self.cat_array[best]] += 1

        posts_out = [self.get_post(i) for i in out]
        status = "warm" if len(hist_ids) >= 3 else "cold"
        return {
            "status": "ok",
            "user_status": status,
            "total_recs": len(posts_out),
            "posts": posts_out,
            "items": posts_out
        }

    def get_post(self, post_id):
        if post_id < 0 or post_id >= NI:
            raise IndexError(f"post_id must be between 0 and {NI - 1}")
        cat_id = int(self.cat_array[post_id])
        return {
            "id": post_id,
            "text": TEXTS[post_id],
            "category": CAT_NAMES[cat_id],
            "category_id": cat_id,
            "day": int(self.day_array[post_id]),
            "quality": round(float(_qual[post_id]), 3)
        }

    def stats(self):
        return {
            "status": "ok",
            "model": "frostbite-nextgen" if (self.frostbite_np is not None or self.frostbite_model is not None) else "two-tower-recsys",
            "version": "2.0" if (self.frostbite_np is not None or self.frostbite_model is not None) else "1.0",
            "posts_indexed": NI,
            "embedding_dim": 128,
            "device": "cpu",
            "categories": CAT_NAMES
        }

_instance = None

def get_recsys_engine():
    global _instance
    if _instance is None:
        _instance = RecsysEngine()
    return _instance

