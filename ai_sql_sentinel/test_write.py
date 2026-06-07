"""
Quick write-path verification.
Run:  python test_write.py
Delete this file after confirming the result.
"""
import json
from dotenv import load_dotenv
load_dotenv()

from AI_SQL_Analyzer.data_sources.repository import (
    store_incident,
    ensure_target_registered,
    connect_repository,
)

print("Connecting to PostgreSQL repository...")
target_id = ensure_target_registered()
print(f"  target_id = {target_id}")

test_analysis = json.dumps({
    "root_cause":          "Test write — verifying end-to-end pipeline",
    "confidence":          0.9,
    "evidence":            ["Write path test triggered manually"],
    "recommended_actions": ["Delete this test row after confirming"],
})

print("Writing test incident...")
inc_id = store_incident(
    target_id     = target_id,
    incident_type = "job_slowdown",
    job_name      = "TEST_WRITE_VERIFICATION",
    current       = 120.0,
    baseline      = 60.0,
    ai_analysis   = test_analysis,
    get_model_fn  = lambda: "test-model",
)

if inc_id:
    print(f"\n✅ SUCCESS — incident written with id={inc_id}")
    print(f"   Check Neon SQL Editor:")
    print(f"   SELECT id, incident_type, job_name, created_at")
    print(f"   FROM public.incidents ORDER BY created_at DESC LIMIT 3;")
else:
    print("\n❌ FAILED — store_incident returned None")
    print("   Check ops_audit.log for details")
