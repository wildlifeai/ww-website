# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the embedding-lifecycle cost estimate."""

from app.domain.embedding_lifecycle import estimate_embedding_cost


def test_estimate_embedding_cost_zero():
    est = estimate_embedding_cost(0)
    assert est == {"image_count": 0, "ms_per_image": 75.0, "gpu_hours": 0.0, "est_usd": 0.0}


def test_estimate_embedding_cost_scales():
    # 100k images @ 75ms = 7,500,000 ms = 2083.33 s = ~2.08 GPU-hours; @ $3/h ≈ $6.25
    est = estimate_embedding_cost(100_000)
    assert est["gpu_hours"] == 2.08
    assert est["est_usd"] == 6.25


def test_estimate_embedding_cost_custom_rates():
    est = estimate_embedding_cost(3600 * 1000, ms_per_image=1.0, gpu_usd_per_hour=2.0)
    # 3.6M images @ 1ms = 3.6M ms = 3600 s = 1.0 GPU-hour → $2.00
    assert est["gpu_hours"] == 1.0
    assert est["est_usd"] == 2.0
