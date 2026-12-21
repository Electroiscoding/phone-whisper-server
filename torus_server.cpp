#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <functional>
#include <mutex>
#include <random>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#ifdef __ARM_NEON
#include <arm_neon.h>
#endif

struct TorusHeader {
    char magic[4];
    uint32_t version;
    uint32_t vocab_size;
    uint32_t d_model;
    uint32_t n_unique;
    uint32_t n_loops;
    uint32_t n_heads;
    uint32_t n_kv_heads;
    uint32_t d_ff;
    uint32_t max_seq_len;
    float rope_theta;
};

struct Q4Block {
    uint16_t d;
    uint8_t qs[16];
};
static_assert(sizeof(Q4Block) == 18, "Q4Block must be 18 bytes");

struct Q8Block {
    float d;
    int8_t qs[32];
};

static inline float fp16_to_fp32(uint16_t h) {
    uint32_t sign = (uint32_t)(h & 0x8000u) << 16;
    uint32_t exp = (h & 0x7C00u) >> 10;
    uint32_t mant = h & 0x03FFu;
    uint32_t out;
    if (exp == 0) {
        if (mant == 0) out = sign;
        else {
            exp = 1;
            while ((mant & 0x0400u) == 0) { mant <<= 1; exp--; }
            mant &= 0x03FFu;
            out = sign | ((exp + 112) << 23) | (mant << 13);
        }
    } else if (exp == 31) {
        out = sign | 0x7F800000u | (mant << 13);
    } else {
        out = sign | ((exp + 112) << 23) | (mant << 13);
    }
    float f;
    std::memcpy(&f, &out, 4);
    return f;
}

class ThreadPool {
public:
    explicit ThreadPool(int n) : n_threads_(std::max(1, n)) {
        for (int i = 1; i < n_threads_; ++i) {
            workers_.emplace_back([this, i]() { worker_loop(i); });
        }
    }
    ~ThreadPool() {
        {
            std::lock_guard<std::mutex> lk(mtx_);
            stop_ = true;
            gen_++;
        }
        cv_.notify_all();
        for (auto &t : workers_) t.join();
    }

    template <typename Fn>
    void parallel_for(int total, Fn &&fn) {
        if (n_threads_ <= 1 || total < 64) {
            fn(0, total);
            return;
        }
        {
            std::lock_guard<std::mutex> lk(mtx_);
            task_fn_ = [&](int tid) {
                int chunk = (total + n_threads_ - 1) / n_threads_;
                int s = tid * chunk;
                int e = std::min(total, s + chunk);
                if (s < e) fn(s, e);
            };
            remaining_.store(n_threads_ - 1, std::memory_order_release);
            gen_++;
        }
        cv_.notify_all();
        task_fn_(0);
        while (remaining_.load(std::memory_order_acquire) > 0) {
            std::this_thread::yield();
        }
    }

private:
    void worker_loop(int tid) {
        uint64_t my_gen = 0;
        while (true) {
            std::unique_lock<std::mutex> lk(mtx_);
            cv_.wait(lk, [&]() { return stop_ || gen_ != my_gen; });
            if (stop_) return;
            my_gen = gen_;
            auto fn = task_fn_;
            lk.unlock();
            fn(tid);
            remaining_.fetch_sub(1, std::memory_order_release);
        }
    }

    int n_threads_;
    std::vector<std::thread> workers_;
    std::mutex mtx_;
    std::condition_variable cv_;
    std::function<void(int)> task_fn_;
    std::atomic<int> remaining_{0};
    uint64_t gen_ = 0;
    bool stop_ = false;
};

static void quantize_q8_row(const float *x, int n, Q8Block *out) {
    int nb = n / 32;
    for (int b = 0; b < nb; ++b) {
        const float *xb = x + b * 32;
        float amax = 0.0f;
        for (int i = 0; i < 32; ++i) {
            float v = std::fabs(xb[i]);
            if (v > amax) amax = v;
        }
        float d = amax / 127.0f;
        float id = d > 0.0f ? 1.0f / d : 0.0f;
        out[b].d = d;
        for (int i = 0; i < 32; ++i) {
            int q = (int)std::lrintf(xb[i] * id);
            out[b].qs[i] = (int8_t)std::max(-127, std::min(127, q));
        }
    }
}

static void dequant_q4_row(const Q4Block *row, int cols, float *out) {
    int nb = cols / 32;
    for (int b = 0; b < nb; ++b) {
        float d = fp16_to_fp32(row[b].d);
        const uint8_t *qs = row[b].qs;
        float *dst = out + b * 32;
        for (int j = 0; j < 16; ++j) {
            uint8_t byte = qs[j];
            dst[2 * j]     = ((int)(byte & 0x0F) - 8) * d;
            dst[2 * j + 1] = ((int)(byte >> 4) - 8) * d;
        }
    }
}

static void matvec_q4_q8(const Q4Block *W, const Q8Block *xq, float *y, int rows, int cols, ThreadPool &pool) {
    const int nb = cols / 32;
#ifdef __ARM_NEON
    const uint8x16_t low_mask = vdupq_n_u8(0x0F);
    const int8x16_t bias8 = vdupq_n_s8(-8);
#endif
    pool.parallel_for(rows, [&](int r_start, int r_end) {
        for (int r = r_start; r < r_end; ++r) {
            const Q4Block *row = W + (size_t)r * nb;
            float sum = 0.0f;
            for (int b = 0; b < nb; ++b) {
                float dw = fp16_to_fp32(row[b].d);
                float dx = xq[b].d;
#ifdef __ARM_NEON
                uint8x16_t packed = vld1q_u8(row[b].qs);
                int8x16_t w_lo = vaddq_s8(vreinterpretq_s8_u8(vandq_u8(packed, low_mask)), bias8);
                int8x16_t w_hi = vaddq_s8(vreinterpretq_s8_u8(vshrq_n_u8(packed, 4)), bias8);
                int8x16x2_t xv = vld2q_s8(xq[b].qs);
                int16x8_t p0 = vmull_s8(vget_low_s8(w_lo), vget_low_s8(xv.val[0]));
                int16x8_t p1 = vmull_s8(vget_high_s8(w_lo), vget_high_s8(xv.val[0]));
                int16x8_t p2 = vmull_s8(vget_low_s8(w_hi), vget_low_s8(xv.val[1]));
                int16x8_t p3 = vmull_s8(vget_high_s8(w_hi), vget_high_s8(xv.val[1]));
                int32x4_t s32 = vpaddlq_s16(vaddq_s16(vaddq_s16(p0, p1), vaddq_s16(p2, p3)));
                int32x2_t s2 = vadd_s32(vget_low_s32(s32), vget_high_s32(s32));
                int32_t isum = vget_lane_s32(s2, 0) + vget_lane_s32(s2, 1);
                sum += (dw * dx) * (float)isum;
#else
                int32_t isum = 0;
                const uint8_t *qs = row[b].qs;
                const int8_t *xs = xq[b].qs;
                for (int j = 0; j < 16; ++j) {
                    isum += ((int)(qs[j] & 0x0F) - 8) * (int)xs[2 * j];
                    isum += ((int)(qs[j] >> 4) - 8) * (int)xs[2 * j + 1];
                }
                sum += (dw * dx) * (float)isum;
#endif
            }
            y[r] = sum;
        }
    });
}

static void rmsnorm(const float *x, const float *w, float *out, int n) {
    float ss = 0.0f;
    for (int i = 0; i < n; ++i) ss += x[i] * x[i];
    float inv = 1.0f / std::sqrt(ss / n + 1e-6f);
    for (int i = 0; i < n; ++i) out[i] = x[i] * inv * w[i];
}

struct BlockPtrs {
    const float *norm1;
    const float *norm2;
    const Q4Block *wq, *wk, *wv, *wo;
    const Q4Block *w1, *w2, *w3;
};

struct TorusModel {
    TorusHeader hdr{};
    void *mmap_ptr = nullptr;
    size_t mmap_len = 0;
    const float *loop_gates = nullptr;
    const float *norm_f = nullptr;
    std::vector<BlockPtrs> blocks;
    const Q4Block *tok_emb = nullptr;

    std::vector<float> rope_cos, rope_sin;
    std::vector<float> k_cache, v_cache;
    std::vector<float> x, xb, q, k, v, att_out, h1, h2, att_scores;
    std::vector<Q8Block> xq, hq;
    ThreadPool *pool = nullptr;

    bool load(const char *path, int threads) {
        pool = new ThreadPool(threads);
        int fd = open(path, O_RDONLY);
        if (fd < 0) return false;
        struct stat st{};
        fstat(fd, &st);
        mmap_len = st.st_size;
        mmap_ptr = mmap(nullptr, mmap_len, PROT_READ, MAP_PRIVATE, fd, 0);
        close(fd);
        if (mmap_ptr == MAP_FAILED) return false;

        const uint8_t *p = (const uint8_t *)mmap_ptr;
        std::memcpy(&hdr, p, sizeof(TorusHeader));
        p += sizeof(TorusHeader);
        if (std::memcmp(hdr.magic, "TORU", 4) != 0 || hdr.version != 1) return false;

        size_t lg_cnt = (size_t)hdr.n_loops * hdr.n_unique * hdr.d_model;
        loop_gates = (const float *)p; p += lg_cnt * sizeof(float);
        norm_f = (const float *)p; p += hdr.d_model * sizeof(float);

        uint32_t head_dim = hdr.d_model / hdr.n_heads;
        uint32_t kv_dim = hdr.n_kv_heads * head_dim;
        auto q4_bytes = [](size_t rows, size_t cols) { return rows * (cols / 32) * sizeof(Q4Block); };

        blocks.resize(hdr.n_unique);
        for (uint32_t i = 0; i < hdr.n_unique; ++i) {
            blocks[i].norm1 = (const float *)p; p += hdr.d_model * sizeof(float);
            blocks[i].norm2 = (const float *)p; p += hdr.d_model * sizeof(float);
            blocks[i].wq = (const Q4Block *)p; p += q4_bytes(hdr.d_model, hdr.d_model);
            blocks[i].wk = (const Q4Block *)p; p += q4_bytes(kv_dim, hdr.d_model);
            blocks[i].wv = (const Q4Block *)p; p += q4_bytes(kv_dim, hdr.d_model);
            blocks[i].wo = (const Q4Block *)p; p += q4_bytes(hdr.d_model, hdr.d_model);
            blocks[i].w1 = (const Q4Block *)p; p += q4_bytes(hdr.d_ff, hdr.d_model);
            blocks[i].w2 = (const Q4Block *)p; p += q4_bytes(hdr.d_ff, hdr.d_model);
            blocks[i].w3 = (const Q4Block *)p; p += q4_bytes(hdr.d_model, hdr.d_ff);
        }
        tok_emb = (const Q4Block *)p;

        uint32_t half_hd = head_dim / 2;
        rope_cos.resize(hdr.max_seq_len * half_hd);
        rope_sin.resize(hdr.max_seq_len * half_hd);
        for (uint32_t t = 0; t < hdr.max_seq_len; ++t) {
            for (uint32_t j = 0; j < half_hd; ++j) {
                double freq = 1.0 / std::pow((double)hdr.rope_theta, (double)(2 * j) / (double)head_dim);
                double ang = (double)t * freq;
                rope_cos[t * half_hd + j] = (float)std::cos(ang);
                rope_sin[t * half_hd + j] = (float)std::sin(ang);
            }
        }
        size_t eff = (size_t)hdr.n_loops * hdr.n_unique;
        k_cache.assign(eff * hdr.max_seq_len * kv_dim, 0.0f);
        v_cache.assign(eff * hdr.max_seq_len * kv_dim, 0.0f);

        x.resize(hdr.d_model);
        xb.resize(hdr.d_model);
        q.resize(hdr.d_model);
        k.resize(kv_dim);
        v.resize(kv_dim);
        att_out.resize(hdr.d_model);
        h1.resize(hdr.d_ff);
        h2.resize(hdr.d_ff);
        att_scores.resize(hdr.max_seq_len);
        xq.resize(hdr.d_model / 32);
        hq.resize(hdr.d_ff / 32);
        return true;
    }

    void forward_token(int token, int pos, float *logits_out, float early_exit_conf, bool *did_early_exit, float temp) {
        uint32_t D = hdr.d_model;
        uint32_t H = hdr.n_heads;
        uint32_t KVH = hdr.n_kv_heads;
        uint32_t HD = D / H;
        uint32_t KVD = KVH * HD;
        uint32_t n_rep = H / KVH;
        uint32_t half_hd = HD / 2;

        dequant_q4_row(tok_emb + (size_t)token * (D / 32), D, x.data());
        const float *cos_t = rope_cos.data() + pos * half_hd;
        const float *sin_t = rope_sin.data() + pos * half_hd;
        *did_early_exit = false;

        auto run_block = [&](uint32_t lp, uint32_t bi) {
            const BlockPtrs &b = blocks[bi];
            uint32_t layer_idx = lp * hdr.n_unique + bi;
            size_t layer_off = (size_t)layer_idx * hdr.max_seq_len * KVD;

            rmsnorm(x.data(), b.norm1, xb.data(), D);
            quantize_q8_row(xb.data(), D, xq.data());
            matvec_q4_q8(b.wq, xq.data(), q.data(), D, D, *pool);
            matvec_q4_q8(b.wk, xq.data(), k.data(), KVD, D, *pool);
            matvec_q4_q8(b.wv, xq.data(), v.data(), KVD, D, *pool);

            for (uint32_t h = 0; h < H; ++h) {
                float *qh = q.data() + h * HD;
                for (uint32_t j = 0; j < half_hd; ++j) {
                    float x1 = qh[2 * j], x2 = qh[2 * j + 1];
                    qh[2 * j]     = x1 * cos_t[j] - x2 * sin_t[j];
                    qh[2 * j + 1] = x1 * sin_t[j] + x2 * cos_t[j];
                }
            }
            for (uint32_t h = 0; h < KVH; ++h) {
                float *kh = k.data() + h * HD;
                for (uint32_t j = 0; j < half_hd; ++j) {
                    float x1 = kh[2 * j], x2 = kh[2 * j + 1];
                    kh[2 * j]     = x1 * cos_t[j] - x2 * sin_t[j];
                    kh[2 * j + 1] = x1 * sin_t[j] + x2 * cos_t[j];
                }
            }

            std::memcpy(k_cache.data() + layer_off + (size_t)pos * KVD, k.data(), KVD * sizeof(float));
            std::memcpy(v_cache.data() + layer_off + (size_t)pos * KVD, v.data(), KVD * sizeof(float));

            float scale = 1.0f / std::sqrt((float)HD);
            for (uint32_t h = 0; h < H; ++h) {
                uint32_t kvh = h / n_rep;
                const float *qh = q.data() + h * HD;
                float max_s = -1e30f;
                for (int t = 0; t <= pos; ++t) {
                    const float *kt = k_cache.data() + layer_off + (size_t)t * KVD + kvh * HD;
                    float dot = 0.0f;
                    for (uint32_t j = 0; j < HD; ++j) dot += qh[j] * kt[j];
                    float s = dot * scale;
                    att_scores[t] = s;
                    if (s > max_s) max_s = s;
                }
                float sum_e = 0.0f;
                for (int t = 0; t <= pos; ++t) {
                    att_scores[t] = std::exp(att_scores[t] - max_s);
                    sum_e += att_scores[t];
                }
                float inv_e = 1.0f / sum_e;
                float *oh = att_out.data() + h * HD;
                std::fill(oh, oh + HD, 0.0f);
                for (int t = 0; t <= pos; ++t) {
                    float p = att_scores[t] * inv_e;
                    const float *vt = v_cache.data() + layer_off + (size_t)t * KVD + kvh * HD;
                    for (uint32_t j = 0; j < HD; ++j) oh[j] += p * vt[j];
                }
            }

            quantize_q8_row(att_out.data(), D, xq.data());
            matvec_q4_q8(b.wo, xq.data(), xb.data(), D, D, *pool);
            for (uint32_t i = 0; i < D; ++i) x[i] += xb[i];

            rmsnorm(x.data(), b.norm2, xb.data(), D);
            quantize_q8_row(xb.data(), D, xq.data());
            matvec_q4_q8(b.w1, xq.data(), h1.data(), hdr.d_ff, D, *pool);
            matvec_q4_q8(b.w2, xq.data(), h2.data(), hdr.d_ff, D, *pool);
            for (uint32_t i = 0; i < hdr.d_ff; ++i) {
                float s = h1[i];
                h1[i] = (s / (1.0f + std::exp(-s))) * h2[i];
            }
            quantize_q8_row(h1.data(), hdr.d_ff, hq.data());
            matvec_q4_q8(b.w3, hq.data(), xb.data(), D, hdr.d_ff, *pool);
            const float *gate = loop_gates + ((size_t)lp * hdr.n_unique + bi) * D;
            for (uint32_t i = 0; i < D; ++i) x[i] = (x[i] + xb[i]) * gate[i];
        };

        for (uint32_t bi = 0; bi < hdr.n_unique; ++bi) run_block(0, bi);

        if (early_exit_conf > 0.0f && logits_out != nullptr) {
            rmsnorm(x.data(), norm_f, xb.data(), D);
            quantize_q8_row(xb.data(), D, xq.data());
            matvec_q4_q8(tok_emb, xq.data(), logits_out, hdr.vocab_size, D, *pool);
            float inv_t = 1.0f / std::max(temp, 1e-5f);
            float mx = -1e30f;
            for (uint32_t i = 0; i < hdr.vocab_size; ++i) {
                float v = logits_out[i] * inv_t;
                if (v > mx) mx = v;
            }
            double sum_e = 0.0;
            for (uint32_t i = 0; i < hdr.vocab_size; ++i) sum_e += std::exp((double)(logits_out[i] * inv_t - mx));
            if (1.0 / sum_e >= early_exit_conf) {
                *did_early_exit = true;
                return;
            }
        }

        for (uint32_t lp = 1; lp < hdr.n_loops; ++lp) {
            for (uint32_t bi = 0; bi < hdr.n_unique; ++bi) run_block(lp, bi);
        }

        if (logits_out != nullptr) {
            rmsnorm(x.data(), norm_f, xb.data(), D);
            quantize_q8_row(xb.data(), D, xq.data());
            matvec_q4_q8(tok_emb, xq.data(), logits_out, hdr.vocab_size, D, *pool);
        }
    }
};

static int sample_token(std::vector<float> &logits, const std::vector<int> &ctx, float temp, int top_k, float rep_pen, std::mt19937 &rng) {
    int V = (int)logits.size();
    if (rep_pen != 1.0f && ctx.size() > 1) {
        size_t start = ctx.size() > 64 ? ctx.size() - 64 : 0;
        std::vector<int> uniq(ctx.begin() + start, ctx.end());
        std::sort(uniq.begin(), uniq.end());
        uniq.erase(std::unique(uniq.begin(), uniq.end()), uniq.end());
        for (int tok : uniq) {
            if (tok >= 0 && tok < V) {
                logits[tok] = logits[tok] > 0 ? logits[tok] / rep_pen : logits[tok] * rep_pen;
            }
        }
    }
    float inv_t = 1.0f / std::max(temp, 1e-5f);
    for (int i = 0; i < V; ++i) logits[i] *= inv_t;

    std::vector<std::pair<float, int>> cands;
    if (top_k > 0 && top_k < V) {
        cands.reserve(V);
        for (int i = 0; i < V; ++i) cands.emplace_back(logits[i], i);
        std::nth_element(cands.begin(), cands.begin() + top_k, cands.end(),
                         [](const auto &a, const auto &b) { return a.first > b.first; });
        cands.resize(top_k);
    } else {
        cands.reserve(V);
        for (int i = 0; i < V; ++i) cands.emplace_back(logits[i], i);
    }
    float mx = -1e30f;
    for (auto &c : cands) if (c.first > mx) mx = c.first;
    std::vector<double> probs(cands.size());
    for (size_t i = 0; i < cands.size(); ++i) probs[i] = std::exp((double)(cands[i].first - mx));
    std::discrete_distribution<size_t> dist(probs.begin(), probs.end());
    return cands[dist(rng)].second;
}

static double json_get_num(const std::string &body, const std::string &key, double def) {
    auto p = body.find("\"" + key + "\"");
    if (p == std::string::npos) return def;
    p = body.find(':', p);
    if (p == std::string::npos) return def;
    return std::strtod(body.c_str() + p + 1, nullptr);
}

static std::vector<int> json_get_int_array(const std::string &body, const std::string &key) {
    std::vector<int> res;
    auto p = body.find("\"" + key + "\"");
    if (p == std::string::npos) return res;
    p = body.find('[', p);
    auto e = body.find(']', p);
    if (p == std::string::npos || e == std::string::npos) return res;
    std::stringstream ss(body.substr(p + 1, e - p - 1));
    std::string item;
    while (std::getline(ss, item, ',')) {
        if (!item.empty()) res.push_back(std::atoi(item.c_str()));
    }
    return res;
}

int main(int argc, char **argv) {
    const char *model_path = nullptr;
    int port = 8004;
    int threads = 4;
    for (int i = 1; i < argc; ++i) {
        if (std::strcmp(argv[i], "-m") == 0 && i + 1 < argc) model_path = argv[++i];
        else if (std::strcmp(argv[i], "--port") == 0 && i + 1 < argc) port = std::atoi(argv[++i]);
        else if (std::strcmp(argv[i], "-t") == 0 && i + 1 < argc) threads = std::atoi(argv[++i]);
    }
    if (!model_path) {
        std::fprintf(stderr, "Usage: %s -m <model.toru> [--port 8004] [-t 4]\n", argv[0]);
        return 1;
    }

    TorusModel model;
    if (!model.load(model_path, threads)) {
        std::fprintf(stderr, "Failed to load model: %s\n", model_path);
        return 1;
    }
    std::printf("Loaded %s (d=%u, blocks=%u, loops=%u, heads=%u/%u, threads=%d)\n",
                model_path, model.hdr.d_model, model.hdr.n_unique, model.hdr.n_loops,
                model.hdr.n_heads, model.hdr.n_kv_heads, threads);
    std::fflush(stdout);

    int srv = socket(AF_INET, SOCK_STREAM, 0);
    int opt = 1;
    setsockopt(srv, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = inet_addr("127.0.0.1");
    addr.sin_port = htons(port);
    if (bind(srv, (sockaddr *)&addr, sizeof(addr)) < 0 || listen(srv, 16) < 0) {
        std::perror("bind/listen");
        return 1;
    }
    std::printf("Listening on http://127.0.0.1:%d\n", port);
    std::fflush(stdout);

    std::mutex mtx;
    std::mt19937 rng(std::random_device{}());

    while (true) {
        int cli = accept(srv, nullptr, nullptr);
        if (cli < 0) continue;
        std::string req;
        char buf[4096];
        size_t content_len = 0;
        size_t hdr_end = std::string::npos;
        while (true) {
            ssize_t n = recv(cli, buf, sizeof(buf), 0);
            if (n <= 0) break;
            req.append(buf, n);
            if (hdr_end == std::string::npos) {
                hdr_end = req.find("\r\n\r\n");
                if (hdr_end != std::string::npos) {
                    auto cl_pos = req.find("Content-Length:");
                    if (cl_pos == std::string::npos) cl_pos = req.find("content-length:");
                    if (cl_pos != std::string::npos && cl_pos < hdr_end) {
                        content_len = (size_t)std::strtoull(req.c_str() + cl_pos + 15, nullptr, 10);
                    }
                }
            }
            if (hdr_end != std::string::npos && req.size() >= hdr_end + 4 + content_len) break;
        }

        std::string resp_body;
        bool streamed = false;
        if (req.rfind("GET /health", 0) == 0) {
            resp_body = "{\"status\":\"ok\"}";
        } else if (req.rfind("POST /generate", 0) == 0 && hdr_end != std::string::npos) {
            std::string body = req.substr(hdr_end + 4, content_len);
            auto tokens = json_get_int_array(body, "tokens");
            int max_tokens = (int)json_get_num(body, "max_tokens", 64);
            float temp = (float)json_get_num(body, "temperature", 0.55);
            int top_k = (int)json_get_num(body, "top_k", 35);
            float rep_pen = (float)json_get_num(body, "rep_penalty", 1.15);
            float ee_conf = (float)json_get_num(body, "early_exit_conf", 0.0);
            int eos_id = (int)json_get_num(body, "eos_token_id", 50256);
            bool do_stream = (body.find("\"stream\":true") != std::string::npos || body.find("\"stream\": true") != std::string::npos);

            if (tokens.empty()) tokens.push_back(eos_id);
            if ((int)tokens.size() >= (int)model.hdr.max_seq_len) {
                tokens.erase(tokens.begin(), tokens.begin() + (tokens.size() - model.hdr.max_seq_len + 1));
            }

            std::lock_guard<std::mutex> lk(mtx);
            auto t0 = std::chrono::steady_clock::now();
            std::vector<float> logits(model.hdr.vocab_size);
            int pos = 0;
            bool ee = false;

            if (do_stream) {
                streamed = true;
                std::string sse_hdr = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: close\r\n\r\n";
                send(cli, sse_hdr.data(), sse_hdr.size(), 0);
            }

            for (size_t i = 0; i < tokens.size(); ++i) {
                bool is_last = (i + 1 == tokens.size());
                model.forward_token(tokens[i], pos++, is_last ? logits.data() : nullptr, is_last ? ee_conf : 0.0f, &ee, temp);
            }
            std::vector<int> out_tokens;
            int ee_cnt = 0;
            for (int g = 0; g < max_tokens && pos < (int)model.hdr.max_seq_len; ++g) {
                int nt = sample_token(logits, tokens, temp, top_k, rep_pen, rng);
                if (nt == eos_id) break;
                out_tokens.push_back(nt);
                tokens.push_back(nt);
                if (do_stream) {
                    std::ostringstream ev;
                    ev << "data: {\"token\":" << nt << ",\"early_exit\":" << (ee ? "true" : "false") << "}\n\n";
                    std::string s = ev.str();
                    if (send(cli, s.data(), s.size(), 0) <= 0) break;
                }
                if (g + 1 < max_tokens && pos < (int)model.hdr.max_seq_len) {
                    model.forward_token(nt, pos++, logits.data(), ee_conf, &ee, temp);
                    if (ee) ee_cnt++;
                }
            }
            double dt = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
            if (do_stream) {
                std::ostringstream ev;
                ev << "data: {\"done\":true,\"generated\":" << out_tokens.size()
                   << ",\"early_exits\":" << ee_cnt
                   << ",\"elapsed_sec\":" << dt
                   << ",\"tok_per_sec\":" << (dt > 0 ? out_tokens.size() / dt : 0.0) << "}\n\n";
                std::string s = ev.str();
                send(cli, s.data(), s.size(), 0);
            } else {
                std::ostringstream os;
                os << "{\"tokens\":[";
                for (size_t i = 0; i < out_tokens.size(); ++i) {
                    if (i) os << ",";
                    os << out_tokens[i];
                }
                os << "],\"generated\":" << out_tokens.size()
                   << ",\"early_exits\":" << ee_cnt
                   << ",\"elapsed_sec\":" << dt
                   << ",\"tok_per_sec\":" << (dt > 0 ? out_tokens.size() / dt : 0.0) << "}";
                resp_body = os.str();
            }
        } else {
            resp_body = "{\"error\":\"not_found\"}";
        }

        if (!streamed) {
            std::ostringstream hdrs;
            hdrs << "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                 << resp_body.size() << "\r\nConnection: close\r\n\r\n" << resp_body;
            std::string full = hdrs.str();
            send(cli, full.data(), full.size(), 0);
        }
        close(cli);
    }
    return 0;
}
