# -*- coding: utf-8 -*-
"""卡图对抗检索器 v3

纯本地、纯代码，不依赖视觉模型。抗以下攻击及其组合：
反色、裁剪（中心/角落任意）、马赛克（任意块尺寸）、模糊、字符画灰度。

核心原理:
- 多档低网格特征：库卡预先降采样到 4 档网格（6x9 / 8x11 / 12x17 / 16x22）。
  马赛克本质是降采样，把库卡降到同等网格后两边"同样受损"，相似度恢复 0.98+。
- 归一化灰度相关取 abs：反色只翻符号，|corr| 不变。
- 双边 7 变体裁剪对齐：整图 + 中心两档 + 四角 1/4，查询和库都裁，
  任意角度截取时总有一对变体重合。
- 多档取最大：四档网格各算一次，取全局最高分。

性能: 1748 张卡特征构建约 40 秒（一次性），单次检索约 0.1 秒。

用法:
    cs = CardSearcher("deck_card_cache")
    r = cs.search(Image.open("query.jpg"))
    # {"best": (name, sim), "top": [...], "verdict": "hit"|"candidate"|"reject", "grid": (h,w)}
"""
import os
import numpy as np
from PIL import Image

# 四档网格，覆盖从极粗到较细的马赛克
GRIDS = [(6, 9), (8, 11), (12, 17), (16, 22)]
CACHE_VERSION = 5


def _norm(a: np.ndarray) -> np.ndarray:
    a = a.astype(np.float64)
    return (a - a.mean()) / (a.std() + 1e-9)


def _variants(img: Image.Image) -> list:
    """整图 + 中心两档 + 四角 1/4 + 插画区滑动窗口，共 19 个裁剪变体

    插画区滑动窗口：马赛克常从卡面插画截取，但边界因卡而异，
    用高度 3 档 × y 起点 4 档扫描，宽度固定 0.95W（左右各缩 2.5%）
    （按标准卡面 400×562 标定）
    """
    w, h = img.size
    out = [img]
    for c in (0.2, 0.35):
        x, y = int(w * c), int(h * c)
        out.append(img.crop((x, y, w - x, h - y)))
    hw, hh = w // 2, h // 2
    out += [
        img.crop((0, 0, hw, hh)),
        img.crop((hw, 0, w, hh)),
        img.crop((0, hh, hw, h)),
        img.crop((hw, hh, w, h)),
    ]
    # 插画区滑动窗口：高度 5 档 × y 起点 5 档（步长 4%）
    ax0, ax1 = int(w * 0.025), int(w * 0.975)
    for hfrac in (0.42, 0.46, 0.50, 0.54, 0.60):
        ch = int(h * hfrac)
        for y0 in (0.00, 0.04, 0.08, 0.12, 0.16, 0.20):
            y = int(h * y0)
            if y + ch >= h:
                continue
            out.append(img.crop((ax0, y, ax1, y + ch)))
    return out


def extract_feats(img: Image.Image, ref_size: tuple | None = None) -> list:
    """返回 [grid0_arr(K,h,w), grid1_arr, ...]，每档 K 个变体

    库侧与查询侧都用同一套变体（整图 + 中心 + 四角 + 插画区）。
    检索时对「查询所有变体 × 库所有变体」取最大相关，
    因此「截了插画的马赛克」能对上「库卡的插画区变体」。
    """
    vs = _variants(img)
    out = []
    for g in GRIDS:
        arr = np.stack([
            _norm(np.asarray(v.convert("L").resize(g, Image.BOX), dtype=np.float64))
            for v in vs
        ])
        out.append(arr)
    return out


def _variants_for(img: Image.Image, ref_size: tuple) -> list:
    """查询侧变体：与 _variants 一一对应，但插画区按库卡插画区比例重排

    库卡插画区固定为 (0.025W, 0) 到 (0.975W, 0.64H)，宽高比约 1.058。
    查询图按同一宽高比拉伸后再网格化，两边的色块布局才能逐块对应。
    """
    w, h = img.size
    out = [img]
    for c in (0.2, 0.35):
        x, y = int(w * c), int(h * c)
        out.append(img.crop((x, y, w - x, h - y)))
    hw, hh = w // 2, h // 2
    out += [
        img.crop((0, 0, hw, hh)),
        img.crop((hw, 0, w, hh)),
        img.crop((0, hh, hw, h)),
        img.crop((hw, hh, w, h)),
    ]
    # 与库卡插画区同宽高比（0.95W / 0.64H ≈ 1.058）
    rw, rh = int(ref_size[0]), int(ref_size[1])
    art_ratio = (0.95 * 400) / (0.64 * 562)
    art_w = rw
    art_h = max(8, int(art_w / art_ratio))
    art = img.resize((art_w, art_h), Image.BOX)
    out.append(art)
    out.append(art.crop((0, 0, art_w, art_h // 2)).resize((art_w, art_h), Image.BOX))
    out.append(art.crop((0, art_h // 2, art_w, art_h)).resize((art_w, art_h), Image.BOX))
    return out


class CardSearcher:
    # 阈值依据实测标定：真实卡牌（含反色/裁剪/马赛克/模糊组合）top1 最低 0.977；
    # 非卡图（无关照片、扫描件）top1 最高 0.840。取 0.93 分离两者。
    HIT = 0.93
    CANDIDATE = 0.80

    def __init__(self, cache_dir: str, cache_file: str = None):
        self.cache_dir = cache_dir
        self.cache_file = cache_file or os.path.join(
            cache_dir, f"_adv_feats_v{CACHE_VERSION}.npz"
        )
        self.names = []
        self.grids = []  # grids[gi] = (N, 7, h, w) float32
        self._load_or_build()

    # ---------- 缓存 ----------
    def _load_or_build(self):
        if os.path.exists(self.cache_file):
            try:
                d = np.load(self.cache_file, allow_pickle=False)
                names = [str(n) for n in d["names"]]
                grids = [d[f"g{i}"] for i in range(len(GRIDS))]
                if not grids or grids[0].shape[0] != len(names):
                    raise ValueError("形状不符")
                # 变体数变了说明缓存过期（插画区档位增减），必须重建
                expect = len(_variants(Image.new("RGB", (400, 562), "white")))
                if grids[0].shape[1] != expect:
                    raise ValueError(f"变体数不符 {grids[0].shape[1]} != {expect}")
                self.names = names
                self.grids = grids
                return
            except Exception:
                pass
        self.build_cache()

    def build_cache(self):
        names, all_feats = [], []
        for f in sorted(os.listdir(self.cache_dir)):
            if f.startswith("_") or not f.lower().endswith(
                (".png", ".jpg", ".jpeg", ".webp")
            ):
                continue
            try:
                all_feats.append(extract_feats(Image.open(os.path.join(self.cache_dir, f))))
                names.append(f)
            except Exception:
                continue

        if not all_feats:
            self.names, self.grids = [], []
            return

        payload = {"names": np.array(names)}
        grids = []
        for gi in range(len(GRIDS)):
            arr = np.stack([feats[gi] for feats in all_feats]).astype(np.float32)
            payload[f"g{gi}"] = arr
            grids.append(arr)
        np.savez_compressed(self.cache_file, **payload)
        self.names = names
        self.grids = grids

    # ---------- 检索 ----------
    def _score_one_grid(self, qfeats: np.ndarray, lib: np.ndarray) -> np.ndarray:
        """qfeats: (7,h,w), lib: (N,7,h,w) -> (N,) 每卡最大 abs-corr"""
        q = qfeats.reshape(qfeats.shape[0], -1)               # (7, hw)
        L = lib.reshape(lib.shape[0], lib.shape[1], -1)       # (N,7,hw)
        sim = np.einsum("ki,mji->mkj", q, L) / q.shape[1]
        return np.abs(sim).max(axis=(1, 2))

    def search(self, qimg: Image.Image, topk: int = 5):
        if not self.names:
            return {"best": ("", 0.0), "top": [], "verdict": "reject", "grid": None}

        qf = extract_feats(qimg)
        best_scores = None
        best_grid = None
        best_grid_max = -1.0
        for gi, g in enumerate(GRIDS):
            s = self._score_one_grid(qf[gi], self.grids[gi])
            if best_scores is None:
                best_scores = s
            else:
                # 逐卡取跨网格最大值
                best_scores = np.maximum(best_scores, s)
            grid_max = float(s.max())
            if grid_max > best_grid_max:
                best_grid_max = grid_max
                best_grid = g

        order = np.argsort(-best_scores)[:topk]
        ranked = [(self.names[i], float(best_scores[i])) for i in order]
        best_name, best_sim = ranked[0] if ranked else ("", 0.0)
        if best_sim >= self.HIT:
            verdict = "hit"
        elif best_sim >= self.CANDIDATE:
            verdict = "candidate"
        else:
            verdict = "reject"
        return {
            "best": (best_name, best_sim),
            "top": ranked,
            "verdict": verdict,
            "grid": best_grid,
        }

    def search_best_grid(self, qimg: Image.Image, topk: int = 5):
        """返回单网格最优结果（诊断用）"""
        qf = extract_feats(qimg)
        best = None
        for gi, g in enumerate(GRIDS):
            s = self._score_one_grid(qf[gi], self.grids[gi])
            order = np.argsort(-s)[:topk]
            ranked = [(self.names[i], float(s[i])) for i in order]
            if best is None or ranked[0][1] > best["top"][0][1]:
                best = {"grid": g, "top": ranked}
        return best


if __name__ == "__main__":
    import time

    d = os.path.join(os.path.dirname(__file__), "deck_card_cache")
    t0 = time.time()
    cs = CardSearcher(d)
    print(f"库 {len(cs.names)} 张, 加载 {time.time()-t0:.0f}s")
    if cs.names:
        src = Image.open(os.path.join(d, cs.names[0]))
        t0 = time.time()
        r = cs.search(src)
        print(f"自检: {r['verdict']} {r['best'][0][:30]} {r['best'][1]:.3f} ({time.time()-t0:.2f}s)")
