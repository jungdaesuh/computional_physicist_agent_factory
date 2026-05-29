"""Tests for the PCA + leave-one-out kNN OOD detector (spec 010 §5.4).

Assert: the threshold is cached at fit time (not recomputed), PCA respects the
dim<=20 cap, an out-of-distribution point is flagged while an in-distribution point
is not, and — the load-bearing guarantee — the in-distribution false-positive rate
on a held-out synthetic set is close to 1 - percentile (§10.6 defense).
"""

from __future__ import annotations

import numpy as np

from factory.surrogate.ood import OODDetector, fit_ood_detector


def _gaussian_cloud(n: int, *, seed: int, shift: float = 0.0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    mean = np.array([1.0, 0.1, 1.0, 4.0]) + shift
    cov = np.diag([0.25, 0.04, 0.09, 1.0])
    return rng.multivariate_normal(mean, cov, size=n).astype(np.float64)


def test_detector_caches_threshold_and_is_serializable() -> None:
    """The cutoff is a cached numeric value persisted inside the detector blob."""
    train = _gaussian_cloud(200, seed=1)
    detector = fit_ood_detector(train, knn_k=5, percentile=0.95)
    assert detector.threshold_distance > 0.0
    assert detector.pca_components <= 20
    assert detector.knn_k == 5
    # Round-trips through JSON without recomputation (same cached threshold).
    reloaded = OODDetector.model_validate_json(detector.model_dump_json())
    assert reloaded.threshold_distance == detector.threshold_distance


def test_in_distribution_point_not_flagged_far_point_flagged() -> None:
    """A point at the cloud centre is in-distribution; a far point is OOD."""
    train = _gaussian_cloud(200, seed=2)
    detector = fit_ood_detector(train, knn_k=5, percentile=0.95)

    centre = (1.0, 0.1, 1.0, 4.0)
    far = (50.0, 50.0, 50.0, 50.0)
    assert detector.is_ood(detector.score(centre)[0]) is False
    assert detector.is_ood(detector.score(far)[0]) is True


def test_loo_knn_false_positive_rate_within_spec_guarantee() -> None:
    """In-distribution FPR ~= 1 - p on a held-out set (the §10.6/§5.4 guarantee)."""
    train = _gaussian_cloud(400, seed=3)
    held_out = _gaussian_cloud(4000, seed=4)  # same distribution, unseen points

    for percentile, target_fpr in ((0.90, 0.10), (0.95, 0.05), (0.99, 0.01)):
        detector = fit_ood_detector(train, knn_k=5, percentile=percentile)
        flagged = sum(
            detector.is_ood(detector.score(tuple(row))[0]) for row in held_out
        )
        observed_fpr = flagged / held_out.shape[0]
        # Empirical FPR tracks the hardcoded 1 - p within a generous tolerance.
        assert abs(observed_fpr - target_fpr) < 0.03, (
            f"p={percentile}: observed FPR {observed_fpr:.4f} far from {target_fpr}"
        )


def test_ood_escalation_rate_on_synthetic_probe_set_meets_acceptance() -> None:
    """A far-away synthetic probe set escalates at >= 95% (Phase A acceptance)."""
    train = _gaussian_cloud(400, seed=5)
    probes = _gaussian_cloud(200, seed=6, shift=20.0)  # clearly out of distribution
    detector = fit_ood_detector(train, knn_k=5, percentile=0.95)
    escalated = sum(detector.is_ood(detector.score(tuple(row))[0]) for row in probes)
    assert escalated / probes.shape[0] >= 0.95
