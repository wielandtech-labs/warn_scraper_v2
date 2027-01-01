"""Facts from filing letters, read by a language model and checked by code.

``facts``     what is asked, and the check of every value against the letter
``models``    the two models that can answer (local Ollama, Claude)
``evaluate``  precision, recall and abstention against the labelled letters
``backfill``  fills what the state did not publish, with where it came from

docs/ml/letter-facts.md has the evaluation.
"""
