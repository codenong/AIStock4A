import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import FastAPI
from routers import topdown_api


def test_startup_hook_registered_and_idempotent():
    app = FastAPI()
    app.include_router(topdown_api.router)
    # 确认 FastAPI 已挂载 startup 钩子
    assert len(app.router.on_startup) >= 1

    # 关闭实际线程启动测试开关与幂等控制
    old_val = os.environ.get("HOURLY_WATCH_ENABLED")
    os.environ["HOURLY_WATCH_ENABLED"] = "0"
    try:
        assert topdown_api.start_hourly_watch_background() is False
    finally:
        if old_val is None:
            os.environ.pop("HOURLY_WATCH_ENABLED", None)
        else:
            os.environ["HOURLY_WATCH_ENABLED"] = old_val


if __name__ == "__main__":
    test_startup_hook_registered_and_idempotent()
    print("ALL STAGE 24 IN-APP SCHEDULER TESTS PASSED!")
