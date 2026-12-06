"""The PII guardrail proxy.

Identifiers are replaced by typed placeholders before any text reaches a model, and restored in
the model's answer afterwards. A blunt second check of the masked text blocks the call if anything
identifier-shaped is left. Standard library only.
"""
