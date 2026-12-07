"""盲盘模片贴签的贝叶斯判定与查印选择。

数据约定（JSON 输入）：
{
  "study": {
     "baseline": "PRESS-A", "candidate": "PRESS-B",
     "bands": [{"code": "G36-40", "min_g": 36, "max_g": 40}, ...]
  },
  "press_readings": [                        # 已认定的分组试压样本（不含盲盘猜测）
     {"band": "G36-40", "arm": "baseline",  "total": 8, "stuck": 3},
     {"band": "G36-40", "arm": "candidate", "total": 8, "stuck": 1}
  ],
  "blind_pairs": [
     {"pair": "P1",
      "trays": [
        {"tray": "P1-X", "pieces": [{"mass_g": 37, "stuck": false}]},
        {"tray": "P1-Y", "pieces": [{"mass_g": 42, "stuck": true}]}
      ]}
  ]
}

模型：
  每个 (模片 arm, 克重组 band) 用独立 Beta(1,1) 先验；试压读数做共轭更新。
  每对盲盘两盘各由一枚模片压成，两种摆法先验等概率 (1/2)。
  似然 = 两盘在各自克重组下、按所猜模片的 Beta-二项预测概率之积；
  同盘允许跨组（逐件按其克重组聚合）。
  后验给出每对的贴签方向与贴反概率，并按
    期望贴错糕件数（主目标）、后验最难辨程度（平手裁决）
  推荐每班唯一一对查底印的盘对。
"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass

from scipy.special import betaln, logsumexp

LOG_HALF = math.log(0.5)


@dataclass
class Band:
    code: str
    min_g: int
    max_g: int

    def contains(self, mass: int) -> bool:
        return self.min_g <= mass <= self.max_g


class BlindTraySolver:
    def __init__(self, spec: dict):
        self.baseline = spec["study"]["baseline"]
        self.candidate = spec["study"]["candidate"]
        self.bands = [Band(**b) for b in spec["study"]["bands"]]
        # Beta 超参数，先验 Beta(1,1)
        self.beta_params: dict[tuple[str, str], list[float]] = {}
        for band in self.bands:
            for arm in ("baseline", "candidate"):
                self.beta_params[(arm, band.code)] = [1.0, 1.0]
        for row in spec["press_readings"]:
            a, b = self.beta_params[(row["arm"], row["band"])]
            n, k = row["total"], row["stuck"]
            self.beta_params[(row["arm"], row["band"])] = [a + k, b + (n - k)]

    def band_of(self, mass: int) -> Band:
        for band in self.bands:
            if band.contains(mass):
                return band
        raise ValueError(f"克重 {mass} 不属于任何登记克重组")

    @staticmethod
    def _log_binom(n: int, k: int) -> float:
        return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)

    def log_beta_binomial(self, arm: str, band_code: str, n: int, k: int) -> float:
        """Beta-二项对数质量函数：n 件中 k 件粘。"""
        a, b = self.beta_params[(arm, band_code)]
        return self._log_binom(n, k) + betaln(k + a, n - k + b) - betaln(a, b)

    def tray_loglik(self, arm: str, pieces: list[dict]) -> float:
        """一盘对指定模片的预测对数似然（按克重组聚合，逐件条件独立）。"""
        agg: dict[str, list[int]] = {}
        for p in pieces:
            band = self.band_of(p["mass_g"]).code
            n, k = agg.get(band, [0, 0])
            agg[band] = [n + 1, k + (1 if p["stuck"] else 0)]
        return sum(self.log_beta_binomial(arm, band_code, n, k)
                   for band_code, (n, k) in agg.items())

    def solve_pair(self, pair: dict) -> dict:
        t0, t1 = pair["trays"]
        # H0：盘0=baseline、盘1=candidate；H1 相反。先验各 1/2。
        ll_h0 = self.tray_loglik("baseline", t0["pieces"]) + self.tray_loglik("candidate", t1["pieces"])
        ll_h1 = self.tray_loglik("candidate", t0["pieces"]) + self.tray_loglik("baseline", t1["pieces"])
        log_norm = logsumexp([ll_h0 + LOG_HALF, ll_h1 + LOG_HALF])
        p_h0 = math.exp(ll_h0 + LOG_HALF - log_norm)
        p_h1 = 1.0 - p_h0
        if p_h0 >= 0.5:
            chosen = {t0["tray"]: self.baseline, t1["tray"]: self.candidate}
            wrong_prob = p_h1
        else:
            chosen = {t0["tray"]: self.candidate, t1["tray"]: self.baseline}
            wrong_prob = p_h0
        pair_pieces = len(t0["pieces"]) + len(t1["pieces"])
        # 贴反 = 两盘标签整体互换，错糕件数即整对总件数
        return {
            "pair": pair["pair"],
            "trays": [t0["tray"], t1["tray"]],
            "log_likelihood": {"H0_t0base_t1cand": ll_h0, "H1_t0cand_t1base": ll_h1},
            "posterior": {"H0": p_h0, "H1": p_h1},
            "labels": chosen,
            "wrong_way_probability": wrong_prob,
            "pieces": pair_pieces,
            "expected_wrong_pieces": wrong_prob * pair_pieces,
        }

    def inspect_recommendation(self, results: list[dict]) -> dict:
        """每班只查一对（两人同时申请也只派一对，需确定性裁决）。

        查底印把该对的贴反概率直接降到 0，期望贴错件数减少量恰为该对的
        E = p_wrong × 整对件数。因此：
          主目标“少贴错几件糕” -> 查 E 最大的一对（减少的错件最多）；
          次目标“不留最难辨一对” -> E 并列时查 p_wrong 最接近 0.5 的一对；
          仍并列 -> 按盘对编号字典序，保证两人申请冲突时只派同一对。
        """
        ranked = sorted(
            results,
            key=lambda r: (-r["expected_wrong_pieces"], -r["wrong_way_probability"], r["pair"]),
        )
        pick = ranked[0]
        hardest = max(results, key=lambda r: r["wrong_way_probability"])
        total_expected = sum(r["expected_wrong_pieces"] for r in results)
        return {
            "inspect_pair": pick["pair"],
            "rule": "先按期望贴错件数 E=p_wrong×件数 取最大；并列取贴反概率最高（最难辨）；再并列按编号",
            "expected_wrong_removed_by_inspection": pick["expected_wrong_pieces"],
            "total_expected_wrong_before_inspection": total_expected,
            "total_expected_wrong_after_inspection": total_expected - pick["expected_wrong_pieces"],
            "hardest_pair_by_posterior": hardest["pair"],
            "hardest_wrong_probability": hardest["wrong_way_probability"],
            "objectives_conflict": hardest["pair"] != pick["pair"],
            "note": "查底印后该对两盘按底印认定、贴反概率归零；底印迟到只归原盘对；猜出的归属不进试压样本。",
        }

    def solve(self, spec: dict) -> dict:
        results = [self.solve_pair(p) for p in spec["blind_pairs"]]
        return {
            "model": "Beta(1,1) 共轭 + Beta-二项预测；每对两种摆法先验 1/2",
            "pairs": results,
            "recommendation": self.inspect_recommendation(results),
        }


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as fh:
        spec = json.load(fh)
    print(json.dumps(BlindTraySolver(spec).solve(spec), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
