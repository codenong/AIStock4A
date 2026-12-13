import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from contracts.chain_contract import parse_and_validate_chain_output
from datasource.global_market_fetcher import OpenAICompatibleLLMClient


class _FlakyLLM(OpenAICompatibleLLMClient):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def chat_json(self, system_prompt: str, user_prompt: str, timeout: int = 45) -> str:
        self.calls += 1
        if self.calls == 1:
            # 模拟 DeepSeek 偶发：包含未转义英文双引号导致的非法 JSON
            return '{"theme": "energy_oil", "event_summary": "XLE单日暴跌4.81%，属"利好出尽"反转", "expectation_gap": "利好出尽/已知消化"}'
        # 第二次带上错误反馈重试后返回合法 JSON
        return json.dumps({
            "theme": "energy_oil",
            "event_summary": "美股能源ETF(XLE)单日放量暴跌4.81%，属「利好出尽」反转",
            "expectation_gap": "利好出尽/已知消化",
            "impact_source": "风险溢价重估",
            "chain_impacts": [{
                "stage": "替代品与受损方",
                "sub_sector": "黄金与贵金属",
                "direction": "利多",
                "mechanism": "避险轮动支撑黄金板块估值修复",
                "is_bottleneck": False,
                "primary_horizon": "short",
                "drive_type": "情绪溢价",
                "confidence": "中"
            }],
            "falsification_signals": ["油价重新突破前高"],
            "key_catalysts_ahead": ["OPEC+产量会议"]
        }, ensure_ascii=False)


def test_clean_and_retry_repair():
    # 1. 本地清洗：去 markdown fence + 去尾随逗号
    dirty = '```json\n{"a": 1, "b": [1, 2,],}\n```'
    cleaned = OpenAICompatibleLLMClient._clean_json_text(dirty)
    assert json.loads(cleaned) == {"a": 1, "b": [1, 2]}

    # 2. 模拟第1次输出非法 JSON，自动带报错重试第2次成功通过 Pydantic 校验
    llm = _FlakyLLM()
    parsed = llm.chat_and_validate("sys", "usr", parse_and_validate_chain_output, max_retries=2)
    assert llm.calls == 2
    assert parsed.theme.value == "energy_oil"
    assert len(parsed.chain_impacts) == 1


if __name__ == "__main__":
    test_clean_and_retry_repair()
    print("ALL STAGE 17 LLM JSON RETRY & REPAIR TESTS PASSED!")
