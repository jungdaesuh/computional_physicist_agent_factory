"""ExtractedEvidence v1 is populated from real paper content and round-trips."""

from __future__ import annotations

from factory.literature.evidence import ExtractedEvidence, extract_evidence


def test_extract_evidence_pulls_methods_simulators_numbers_and_limitations() -> None:
    evidence = extract_evidence(
        "W1",
        title="Bayesian optimization of stellarator coils with VMEC",
        abstract=(
            "We use bayesian optimization and a finite element method with the VMEC "
            "and SIMSOPT codes. The field reached 5.2 tesla and runtime was 30 seconds. "
            "However, the approach did not improve confinement and showed no significant effect."
        ),
        text="",
    )

    assert "bayesian optimization" in evidence.methods
    assert "finite element" in evidence.methods
    assert "vmec" in evidence.simulators
    assert "simsopt" in evidence.simulators
    units = {result.unit for result in evidence.numerical_results}
    assert "tesla" in units and "seconds" in units
    assert evidence.has_negative_result
    assert any("did not improve" in limitation for limitation in evidence.limitations)


def test_extract_evidence_is_content_dependent() -> None:
    a = extract_evidence(
        "A", title="finite element coil study", abstract="finite element analysis", text=""
    )
    b = extract_evidence(
        "B", title="monte carlo transport", abstract="monte carlo simulation", text=""
    )

    assert a.methods != b.methods
    assert "finite element" in a.methods
    assert "monte carlo" in b.methods


def test_evidence_roundtrips_through_json() -> None:
    original = extract_evidence(
        "W1",
        title="VMEC stellarator study",
        abstract="finite element method reached 3.5 tesla but failed to converge",
        text="",
    )

    reloaded = ExtractedEvidence.from_json_object(original.to_json_object())

    assert reloaded == original


def test_empty_paper_yields_empty_but_valid_evidence() -> None:
    evidence = extract_evidence("W1", title="Untitled", abstract="", text="")

    assert evidence.work_id == "W1"
    assert evidence.methods == ()
    assert not evidence.has_negative_result
