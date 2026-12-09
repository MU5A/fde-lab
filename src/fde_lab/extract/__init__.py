"""Day 7: field extraction from noisy scanned pre-authorization forms.

The scan itself is simulated: `form.py` lays a request out as the text of a faxed form and
`noise.py` damages that text the way OCR output is damaged. No pixels and no OCR engine are
involved. What is real is the extractor, its typed repair, its cross-checks, and the rule that a
form it cannot vouch for goes to a person instead of into the claims platform.
"""
