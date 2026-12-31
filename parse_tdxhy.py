from pathlib import Path
import re
import pandas as pd


def load_tdxzs_map(tdxzs_path: str | Path) -> dict[str, dict]:
    """自动识别 tdxzs3.cfg 中的行业编码列（Txxxx / Xxxxx），建立映射字典"""
    code_map = {}
    hy_pattern = re.compile(r"^[TX]\d{2,6}$")

    with open(tdxzs_path, "r", encoding="gbk", errors="ignore") as f:
        for line in f:
            parts = [p.strip() for p in line.strip().split("|") if p.strip()]
            if len(parts) < 2:
                continue

            # 兼容同一行可能包含编码的情况
            hy_code = next((p for p in parts if hy_pattern.match(p)), None)
            if hy_code:
                code_map[hy_code] = {
                    "name": parts[0],
                    "index_code": parts[1] if len(parts) > 1 else "",
                }
    return code_map


def resolve_levels(raw_code: str, zs_map: dict[str, dict]) -> dict[str, str]:
    """将 T110201 或 X500102 拆解为一/二/三级名称及最细粒度名称"""
    l1_code = raw_code[:3] if len(raw_code) >= 3 else ""
    l2_code = raw_code[:5] if len(raw_code) >= 5 else ""
    l3_code = raw_code[:7] if len(raw_code) >= 7 else ""

    l1_name = zs_map.get(l1_code, {}).get("name", "")
    l2_name = zs_map.get(l2_code, {}).get("name", "")
    l3_name = zs_map.get(l3_code, {}).get("name", "")

    return {
        "l1": l1_name,
        "l2": l2_name,
        "l3": l3_name,
        "leaf": l3_name or l2_name or l1_name,
    }


def parse_dual_industry(tdxhy_path: str | Path, tdxzs_path: str | Path) -> pd.DataFrame:
    zs_map = load_tdxzs_map(tdxzs_path)
    if not zs_map:
        raise ValueError(f"未在 {tdxzs_path} 中匹配到 T/X 行业编码，请检查文件内容")

    market_prefix = {"0": "sz", "1": "sh", "2": "bj"}
    tdx_pattern = re.compile(r"^T\d{2,6}$")
    ths_pattern = re.compile(r"^X\d{2,6}$")
    rows = []

    with open(tdxhy_path, "r", encoding="gbk", errors="ignore") as f:
        for line in f:
            parts = [p.strip() for p in line.strip().split("|")]
            if len(parts) < 3 or not parts[1]:
                continue

            market, code = parts[0], parts[1]
            symbol = f"{market_prefix.get(market, '')}{code}"

            # 动态匹配整行中的通达信(T)和同花顺(X)行业码，避免不同版本列索引偏移
            tdx_code = next((p for p in parts[2:] if tdx_pattern.match(p)), "")
            ths_code = next((p for p in parts[2:] if ths_pattern.match(p)), "")

            tdx_info = resolve_levels(tdx_code, zs_map)
            ths_info = resolve_levels(ths_code, zs_map)

            rows.append({
                "symbol": symbol,
                "code": code,
                # 通达信研究行业
                "tdx_code": tdx_code,
                "tdx_l1": tdx_info["l1"],
                "tdx_l2": tdx_info["l2"],
                "tdx_l3": tdx_info["l3"],
                "tdx_leaf": tdx_info["leaf"],
                # 同花顺行业
                "ths_code": ths_code,
                "ths_l1": ths_info["l1"],
                "ths_l2": ths_info["l2"],
                "ths_l3": ths_info["l3"],
                "ths_leaf": ths_info["leaf"],
            })

    return pd.DataFrame(rows)


if __name__ == "__main__":
    tdx_root = '/home/arrow/.var/app/cn.com.tdx/data/cellar/pfx/dosdevices/c:/new_tdx'
    base_dir = Path(f"{tdx_root}/T0002/hq_cache")
    zs_file = base_dir / "tdxzs3.cfg" if (base_dir / "tdxzs3.cfg").exists() else base_dir / "tdxzs.cfg"
    df = parse_dual_industry(base_dir / "tdxhy.cfg", zs_file)
    print(df.head(10))
    df.to_csv("tdxhy_export.csv")

    cols = ["symbol", "tdx_code", "tdx_leaf", "ths_code", "ths_l1", "ths_l2", "ths_l3"]

    print(df[cols].head(10))


# if __name__ == "__main__":
#     tdx_root = '/home/arrow/.var/app/cn.com.tdx/data/cellar/pfx/dosdevices/c:/new_tdx'
#     tdxhy_cfg = f"{tdx_root}/T0002/hq_cache/tdxhy.cfg"
#     df = parse_tdxhy_cfg(tdxhy_cfg)
#     df2 = df[["symbol", "tdx_hy", "ths_hy"]]
#     df2.to_csv("tdxhy_export.csv")
#     print(df2.head())
