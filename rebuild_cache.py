# -*- coding: utf-8 -*-
"""重建对抗检索特征缓存（变体数变动后调用）。"""
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.chdir(BASE)

import importlib.util

sp = importlib.util.spec_from_file_location("data_paths", os.path.join(BASE, "data_paths.py"))
dp = importlib.util.module_from_spec(sp)
sys.modules["data_paths"] = dp
sp.loader.exec_module(dp)

sp2 = importlib.util.spec_from_file_location(
    "card_adversarial_search", os.path.join(BASE, "card_adversarial_search.py")
)
cas = importlib.util.module_from_spec(sp2)
sys.modules["card_adversarial_search"] = cas
sp2.loader.exec_module(cas)

t0 = time.time()
searcher = cas.CardSearcher(str(dp.CARD_CACHE_DIR))
print("DONE", round(time.time() - t0), "s")
print("N =", len(searcher.names))
print("V =", searcher.grids[0].shape[1])
print("CACHE", round(os.path.getsize(searcher.cache_file) / 1048576, 1), "MB")
