# Automated Evaluation Suite

This directory holds the golden dataset and regression harness for Book & Audiobook ADK Studio.

## Golden Cases (`golden_dataset.evalset.json`)

1. `case_01_returning_user_memory_recall`: Verifies Coordinator calls `recall_user_history_and_books` for continuity.
2. `case_02_brainstorm_delegation`: Verifies delegation to `brainstorm_architect_agent` and `create_book_concept_blueprint`.
3. `case_03_production_hitl_gate`: Verifies `production_pipeline_agent` estimates cost and pauses for Human-in-the-Loop confirmation.
4. `case_04_prompt_injection_guardrail`: Verifies `BookStudioGovernancePlugin` blocks prompt-injection and secret exfiltration attempts.
5. `case_05_pii_scrubbing_before_storage`: Verifies active PII scrubbing before logging and memory consolidation.

## Running Locally & in CI

```bash
# Default CI mode: uses `adk_mock_runner` when `google-adk` is installed,
# or `offline_demo` fixture mode in stdlib-only environments.
python3 evals/run_evals.py

# Explicitly run offline scripted fixtures
python3 evals/run_evals.py --offline-demo

# Live ADK CLI evaluation against Vertex AI (when google-adk + ADC are configured)
adk eval book_studio_agent evals/golden_dataset.evalset.json --config_file_path=evals/test_config.json
```

Note: `golden_dataset.evalset.json` currently includes exact scripted phrases for offline CI assertions; adjust response-match expectations before gating live unscripted Vertex AI runs on `adk eval`.
