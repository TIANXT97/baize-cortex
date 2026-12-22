from baize.intelligence.phase_detector import PhaseDetector


def test_phase_detector_defaults_to_drex_max_v2():
    assert PhaseDetector().drex_model == "drex-max-v2"


if __name__ == "__main__":
    test_phase_detector_defaults_to_drex_max_v2()
    print("✅ Drex 默认模型测试通过")
