from backend.config import get_config

cfg = get_config()
print("screening:", {k: cfg.get("screening", {}).get(k) for k in
                     ("analyze_parallel", "deep_analyze_limit", "max_candidates")})
print("analysis:", cfg.get("analysis"))
try:
    from backend.engine.analyst import get_llm_config
    llm = get_llm_config()
    print("llm:", {k: llm.get(k) for k in ("provider", "deep_model", "quick_model",
                                          "max_debate_rounds", "max_risk_discuss_rounds")})
except Exception as e:
    print("llm cfg error", e)
