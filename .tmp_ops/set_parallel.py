from backend.config import get_config, save_config, reload_config

print("before:", get_config().get("screening", {}).get("analyze_parallel"),
      "deep_limit:", get_config().get("screening", {}).get("deep_analyze_limit"))
save_config({"screening": {"analyze_parallel": 6}})
reload_config()
print("after:", get_config().get("screening", {}).get("analyze_parallel"))
