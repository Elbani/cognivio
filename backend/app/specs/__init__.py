"""Spec-driven development layer: requirements, changes, and verification evidence.

This package is deliberately isolated from the knowledge-base code in app/api: it reads
the same team/org/API-key context but keeps its own collections (requirements, changes,
evidence) and only touches memories through the narrow `relevant_requirements` call that
prime_context uses. If the verifier and the knowledge base ever split into two products,
this package moves out as a unit.
"""
