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
CACHE_VERSION = 6


def _norm(a: np.ndarray) -> np.ndarray:
    a = a.astype(np.float64)
    return (a - a.mean()) / (a.std() + 1e-9)


def _color_feat(img: Image.Image) -> np.ndarray:
    """全局色彩特征：RGB 通道均值向量，去亮度归一化。

    攻击图（反色/截段）会翻转色相关系，查询侧因此同时存正向与反向两份。
    返回形状 (2,3)：[正向RGB偏移, 反色RGB偏移]，均去除亮度分量。
    """
    a = np.asarray(img.convert("RGB").resize((64, 64), Image.BOX), dtype=np.float64)
    mean = a.mean(axis=(0, 1))                          # (3,)
    # 去亮度：减去通道均值，得到纯色偏移
    chroma = mean - mean.mean()
    n = np.linalg.norm(chroma)
    if n < 1e-6:
        chroma = np.zeros(3)
    else:
        chroma = chroma / n
    return np.stack([chroma, -chroma])                  # (2,3) 正反两份


def is_mosaic(img: Image.Image) -> bool:
    """判断是不是马赛克图（大色块拼贴）。

    依据：8x8 小窗灰度标准差，平坦窗占比超过 0.3 即视为马赛克。
    实测：马赛克攻击图 0.69，正常卡图与反色攻击图都在 0.02 以下。
    """
    a = np.asarray(img.convert("RGB").resize((175, 175), Image.BOX), dtype=np.float64)
    g = a.mean(axis=2)
    intra = [
        g[i : i + 8, j : j + 8].std()
        for i in range(0, g.shape[0] - 8 + 1, 8)
        for j in range(0, g.shape[1] - 8 + 1, 8)
    ]
    return float((np.asarray(intra) < 1.5).mean()) > 0.3


def _mosaic_blocks(img: Image.Image) -> np.ndarray:
    """提取马赛克图的色块中心色。

    用行列差分找块边界，块内取中位数（抗边缘污染）。
    返回 (N,3) 的 RGB 块颜色数组；边界检测失败时退化为 4x5 网格。
    """
    a = np.asarray(img.convert("RGB")).astype(np.float64)
    g = a.mean(axis=2)
    col_diff = np.abs(np.diff(g, axis=1)).max(axis=0)
    row_diff = np.abs(np.diff(g, axis=0)).max(axis=1)
    col_idx = list(np.where(col_diff > 30)[0] + 1)
    row_idx = list(np.where(row_diff > 30)[0] + 1)
    # 差分过碎（>10块）说明不是规整马赛克，退回 4x5
    if len(col_idx) > 8 or len(row_idx) > 10:
        col_idx, row_idx = [4, 8, 12], [5, 10, 15]
    xs = [0] + col_idx + [a.shape[1]]
    ys = [0] + row_idx + [a.shape[0]]
    blocks = []
    for r in range(len(ys) - 1):
        for c in range(len(xs) - 1):
            block = a[ys[r] : ys[r + 1], xs[c] : xs[c + 1]]
            if block.size == 0:
                continue
            blocks.append(np.median(block.reshape(-1, 3), axis=0))
    if not blocks:
        m = np.asarray(img.convert("RGB").resize((4, 5), Image.BOX)).astype(float)
        blocks = list(m.reshape(-1, 3))
    return np.asarray(blocks)


def _bidir_block_dist(qb: np.ndarray, pool: np.ndarray) -> float:
    """双向块距离：查询块贪心匹配库池 + 库块到查询色集的最近距离。

    正向（贪心一对一）捕捉「查询的每块颜色都在库里」；
    反向（0.3 权重）惩罚「库里大块颜色查询里根本没有」，
    单用正向会被大地色系的同色调卡骗到。
    """
    d1 = np.linalg.norm(qb[:, None, :] - pool[None, :, :], axis=2)
    total, used = 0.0, np.zeros(len(pool), dtype=bool)
    for i in range(len(qb)):
        dd = d1[i].copy()
        dd[used] = 1e9
        j = int(np.argmin(dd))
        used[j] = True
        total += dd[j]
    forward = total / max(1, len(qb))
    d2 = np.linalg.norm(pool[:, None, :] - qb[None, :, :], axis=2).min(axis=1)
    backward = float(d2.mean())
    return forward + 0.3 * backward


def _art_region(img: Image.Image) -> Image.Image:
    """标准卡面插画区：x∈[2.5%,97.5%], y∈[0,64%]"""
    w, h = img.size
    return img.crop((int(w * 0.025), 0, int(w * 0.975), int(h * 0.64)))


def _variants(img: Image.Image) -> list:
    """整图 + 中心两档 + 四角 1/4 + 插画区滑动窗口 + 插画区小窗，共 31 个裁剪变体

    插画区滑动窗口：马赛克常从卡面插画截取，但边界因卡而异，
    用高度 3 档 × y 起点 4 档扫描，宽度固定 0.95W（左右各缩 2.5%）
    （按标准卡面 400×562 标定）
    插画区小窗：amjya 攻击只截插画一小块（100-160px 级）再反色，
    额外铺 2×2 半窗和 3×3 小窗，覆盖任意局部截取。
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
    # 插画区滑动窗口：高度 3 档 × y 起点 4 档（步长 4%）
    ax0, ax1 = int(w * 0.025), int(w * 0.975)
    for hfrac in (0.42, 0.50, 0.58):
        ch = int(h * hfrac)
        for y0 in (0.00, 0.06, 0.12, 0.18):
            y = int(h * y0)
            if y + ch >= h:
                continue
            out.append(img.crop((ax0, y, ax1, y + ch)))
    # 插画区小窗族（针对「截插画一段」攻击）
    # 实测：等比 0.36 / 0.45 两档，每档叠「4×4 等距 + 6×6 等距」两套位置网格。
    # 单用 4×4 咬住图2（0.868），单用 6×6 咬住图1（0.946），合并后两者兼顾。
    # 位置对齐比单纯加密网格更关键，因此两套网格并存而不是一味细化。
    ay0, ay1 = 0, int(h * 0.64)
    aw, ah = ax1 - ax0, ay1 - ay0
    for frac in (0.36, 0.45):
        cw, chh = int(aw * frac), int(ah * frac)
        if cw < 12 or chh < 12:
            continue
        rx, ry = max(0, aw - cw), max(0, ah - chh)
        spots = {(rx * i // 3, ry * j // 3) for i in range(4) for j in range(4)}
        spots |= {(rx * i // 5, ry * j // 5) for i in range(6) for j in range(6)}
        for x0, y0 in sorted(spots):
            out.append(img.crop((ax0 + x0, ay0 + y0, ax0 + x0 + cw, ay0 + y0 + chh)))
    return out


def extract_feats(img: Image.Image, ref_size: tuple | None = None) -> list:
    """库侧特征：返回 [grid0_arr(K,h,w), grid1_arr, ...]，每档 K 个变体

    库侧铺满全部裁剪变体（整图 + 中心 + 四角 + 插画区滑动窗 + 插画区小窗），
    这样任意局部截取的查询图都能在库里找到对应窗口。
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


def extract_query_feats(img: Image.Image) -> list:
    """查询侧特征：只用 8 个基础变体，库侧负责穷举窗口

    查询图通常本身就是「被攻击后的整图」，
    再对它做局部裁剪没有意义（等于二次裁剪），只会放大算量。
    因此查询侧保留整图 + 两档中心 + 四角 + 插画区比例归一共 8 个变体，
    小窗覆盖全部交给库侧的 _variants。
    """
    w, h = img.size
    vs = [img]
    for c in (0.2, 0.35):
        x, y = int(w * c), int(h * c)
        vs.append(img.crop((x, y, w - x, h - y)))
    hw, hh = w // 2, h // 2
    vs += [
        img.crop((0, 0, hw, hh)),
        img.crop((hw, 0, w, hh)),
        img.crop((0, hh, hw, h)),
        img.crop((hw, hh, w, h)),
    ]
    # 归一到库卡插画区宽高比（0.95W / 0.64H ≈ 1.058），消除截取边界带来的拉伸差
    art_ratio = (0.95 * 400) / (0.64 * 562)
    aw = 320
    ah = max(8, int(aw / art_ratio))
    vs.append(img.resize((aw, ah), Image.BOX))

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
    # 粗筛后进入密集窗口精修的候选数
    REFINE_TOP = 20

    def __init__(self, cache_dir: str, cache_file: str = None):
        self.cache_dir = cache_dir
        self.cache_file = cache_file or os.path.join(
            cache_dir, f"_adv_feats_v{CACHE_VERSION}.npz"
        )
        self.names = []
        self.grids = []  # grids[gi] = (N, 7, h, w) float32
        self.colors = []  # (N, 2, 3) 每卡正反两份色偏移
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
                # 色彩特征缺失说明是旧缓存，重建
                if "colors" not in d:
                    raise ValueError("缺色彩特征")
                self.names = names
                self.grids = grids
                self.colors = d["colors"]
                return
            except Exception:
                pass
        self.build_cache()

    def build_cache(self):
        names, all_feats, all_colors = [], [], []
        for f in sorted(os.listdir(self.cache_dir)):
            if f.startswith("_") or not f.lower().endswith(
                (".png", ".jpg", ".jpeg", ".webp")
            ):
                continue
            try:
                img = Image.open(os.path.join(self.cache_dir, f))
                all_feats.append(extract_feats(img))
                all_colors.append(_color_feat(img))
                names.append(f)
            except Exception:
                continue

        if not all_feats:
            self.names, self.grids, self.colors = [], [], []
            return

        payload = {"names": np.array(names)}
        grids = []
        for gi in range(len(GRIDS)):
            arr = np.stack([feats[gi] for feats in all_feats]).astype(np.float32)
            payload[f"g{gi}"] = arr
            grids.append(arr)
        colors = np.stack(all_colors).astype(np.float32)      # (N,2,3)
        payload["colors"] = colors
        np.savez_compressed(self.cache_file, **payload)
        # 主缓存重建后旧马赛克池作废
        pool_file = os.path.join(
            self.cache_dir, f"_mosaic_pools_v{CACHE_VERSION}.npz"
        )
        if os.path.exists(pool_file):
            try:
                os.remove(pool_file)
            except Exception:
                pass
        if hasattr(self, "_mosaic_pools"):
            del self._mosaic_pools
        self.names = names
        self.grids = grids
        self.colors = colors

    # ---------- 检索 ----------
    def _score_one_grid(self, qfeats: np.ndarray, lib: np.ndarray) -> np.ndarray:
        """qfeats: (7,h,w), lib: (N,7,h,w) -> (N,) 每卡最大 abs-corr"""
        q = qfeats.reshape(qfeats.shape[0], -1)               # (7, hw)
        L = lib.reshape(lib.shape[0], lib.shape[1], -1)       # (N,7,hw)
        sim = np.einsum("ki,mji->mkj", q, L) / q.shape[1]
        return np.abs(sim).max(axis=(1, 2))

    def search(self, qimg: Image.Image, topk: int = 5, refine: bool = True):
        """粗筛全库 → 对候选卡做密集窗口精修。

        马赛克图走独立通道：is_mosaic 判定后直接用双向块距离全库排序，
        因为马赛克的色块是插画区碎块打乱重排，灰度相关和窗口匹配都失效。

        普通图走灰度相关粗筛 + 密集窗口精修 + 色彩调制。
        """
        if not self.names:
            return {"best": ("", 0.0), "top": [], "verdict": "reject", "grid": None}

        if is_mosaic(qimg):
            return self._search_mosaic(qimg, topk)

        qf = extract_query_feats(qimg)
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

        # 色彩方向分：查询正反色偏移 × 库卡正反色偏移，取最大
        # 注意统一 float64，float32 混算会在 einsum 路径下全零
        # 灰度攻击图（纯黑白）色偏移恒为零向量，色彩通道整体禁用，
        # 否则所有卡都被无差别压 0.8 倍（Ju88 案例就是这样 0.9439→0.7551）
        a = np.asarray(qimg.convert("RGB").resize((64, 64), Image.BOX), dtype=np.float64)
        mx = a.max(axis=2)
        mn = a.min(axis=2)
        sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-9), 0.0)
        if float(sat.mean()) < 0.02:
            color_sim = None
        else:
            qc = _color_feat(qimg).astype(np.float64)      # (2,3)
            color_sim = np.max(
                qc @ np.asarray(self.colors, dtype=np.float64).transpose(0, 2, 1), axis=(1, 2)
            )

        # 粗筛候选池
        pool_n = max(topk, self.REFINE_TOP) if refine else topk
        pool_idx = np.argsort(-best_scores)[:pool_n]
        pool = [(int(i), float(best_scores[i])) for i in pool_idx]

        if refine:
            refined = []
            qcache = {}
            for idx, coarse in pool:
                fine, fg = self._refine_window(qimg, self.names[idx], qcache)
                refined.append((idx, max(coarse, fine), fg))
            refined.sort(key=lambda x: -x[1])
            pool = [(i, v) for i, v, _ in refined]
            best_grid = refined[0][2] if refined else best_grid

        # 融合：灰度为主，色彩做乘法调制（0.8 + 0.2×color_sim ∈ [0.6, 1.0]）
        # 色彩同向 ≈1 不加分，反向压到 0.6 倍。
        # 这样正常卡满分仍是 1.0，只有「构图相近但配色不符」的会被压。
        # 纯黑白图 color_sim=None，跳过调制，纯灰度分。
        if color_sim is None:
            fused = np.array([v for i, v in pool])
        else:
            fused = np.array(
                [v * (0.8 + 0.2 * float(color_sim[i])) for i, v in pool]
            )
        order = np.argsort(-fused)
        ranked = [
            (self.names[int(pool[i][0])], float(fused[i])) for i in order[:topk]
        ]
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

    def _load_mosaic_pools(self) -> dict:
        """马赛克块池缓存（12x12 插画区色块），检索时直接读 npz。

        池文件名跟随 CACHE_VERSION，缓存主体重建时一并重建。
        """
        if hasattr(self, "_mosaic_pools"):
            return self._mosaic_pools
        path = os.path.join(
            self.cache_dir, f"_mosaic_pools_v{CACHE_VERSION}.npz"
        )
        if os.path.exists(path):
            try:
                d = np.load(path, allow_pickle=False)
                self._mosaic_pools = {k: d[k] for k in d.files}
                return self._mosaic_pools
            except Exception:
                pass
        pools = {}
        for name in self.names:
            try:
                img = Image.open(os.path.join(self.cache_dir, name)).convert("RGB")
                pools[name] = np.asarray(
                    _art_region(img).resize((12, 12), Image.BOX),
                    dtype=np.float64,
                ).reshape(-1, 3)
            except Exception:
                continue
        try:
            np.savez_compressed(path, **pools)
        except Exception:
            pass
        self._mosaic_pools = pools
        return pools

    def _search_mosaic(self, qimg: Image.Image, topk: int = 5):
        """马赛克图专用通道：双向块距离全库排序。

        马赛克 = 插画区碎块打乱重排，位置信息作废，
        只剩「颜色多重集」可用。块距离越小越像。
        分数归一：1 - dist/40，截断到 [0,1]；
        实测真卡距离 11-13，无关卡 25+，40 归一后区分度足够。
        """
        qb = _mosaic_blocks(qimg)
        pools = self._load_mosaic_pools()
        dists = []
        for name in self.names:
            pool = pools.get(name)
            if pool is None:
                dists.append((name, 1e9))
                continue
            dists.append((name, _bidir_block_dist(qb, pool)))
        dists.sort(key=lambda x: x[1])
        ranked = []
        for name, dist in dists[:topk]:
            score = max(0.0, min(1.0, 1.0 - dist / 25.0))
            ranked.append((name, score))
        best_name, best_sim = ranked[0] if ranked else ("", 0.0)
        # 马赛克通道的分距天生小（同色调卡扎堆），verdict 看断档不看绝对分：
        # 第一名比第二名断档 8% 以上才算 hit，否则第一名保底 candidate
        if len(ranked) >= 2:
            d1, d2 = dists[0][1], dists[1][1]
            verdict = "hit" if d1 < d2 * 0.92 else "candidate"
        else:
            verdict = "candidate" if best_name else "reject"
        return {
            "best": (best_name, best_sim),
            "top": ranked,
            "verdict": verdict,
            "grid": None,
        }

    def _refine_window(self, qimg: Image.Image, lib_name: str, qcache: dict | None = None):
        """对单张库卡穷举窗口，返回 (最佳 abs-corr, 网格)"""
        path = os.path.join(self.cache_dir, lib_name)
        try:
            lib = Image.open(path).convert("L")
        except Exception:
            return 0.0, None
        W, H = lib.size
        best_v, best_g = 0.0, GRIDS[0]
        # 查询图各网格归一化特征（多次复用，避免每窗重算）
        if qcache is None:
            qcache = {}
        for gg in GRIDS[:3]:
            if gg not in qcache:
                qcache[gg] = _norm(
                    np.asarray(qimg.convert("L").resize(gg, Image.BOX), dtype=np.float64)
                )
        # 插画区（0.025W..0.975W, 0..0.64H）内密集扫窗
        ax0, ax1 = int(W * 0.025), int(W * 0.975)
        ay1 = int(H * 0.64)
        aw = ax1 - ax0
        for nwin in (2, 3, 4):
            cw, chh = aw // nwin, ay1 // nwin
            if cw < 12 or chh < 12:
                continue
            sx = max(6, cw // 5)
            sy = max(6, chh // 5)
            for y0 in range(0, ay1 - chh + 1, sy):
                for x0 in range(ax0, ax1 - cw + 1, sx):
                    crop = lib.crop((x0, y0, x0 + cw, y0 + chh))
                    for gg in GRIDS[:3]:
                        bb = _norm(
                            np.asarray(crop.resize(gg, Image.BOX), dtype=np.float64)
                        )
                        aa = qcache[gg]
                        if aa.shape != bb.shape:
                            continue
                        v = abs(float((aa * bb).mean()))
                        if v > best_v:
                            best_v, best_g = v, gg
        return best_v, best_g

    def search_best_grid(self, qimg: Image.Image, topk: int = 5):
        """返回单网格最优结果（诊断用）"""
        qf = extract_query_feats(qimg)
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
