"""Day 12: local quantized inference.

A 4-bit quantized model (qwen2.5:0.5b, Q4_K_M, served by Ollama on loopback) reads the masked
referral note and quotes what it says about prior treatment, red-flag findings and supporting
documents. Code checks every quote against the note, does the arithmetic, applies the gold routing
rules with facts from the system of record, and hands the result to the Day 6 workflow, whose
sign-off gate does not change. See docs/inference.md.
"""
