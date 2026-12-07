"""Translate the existing Piper suite wire format at the local TRT server boundary."""

import numpy as np


class PiperPolicy:
    def __init__(self, policy, language_key="task"):
        self.policy = policy
        self.language_key = language_key

    def reset(self, options=None):
        return self.policy.reset(options)

    def get_modality_config(self):
        return self.policy.get_modality_config()

    def get_action(self, observation, options=None):
        arm = observation["state"]["arm"]
        grip = observation["state"]["gripper"]
        if (
            arm.shape != (1, 1, 6)
            or grip.shape != (1, 1, 1)
            or not all(np.isfinite(x).all() for x in (arm, grip))
        ):
            raise ValueError("Piper 관절 피드백 형식 오류")
        video = {
            "external_camera": observation["video"]["usb_front"],
            "wirst_camera": observation["video"]["d405_rgb"],
        }
        if any(x.shape != (1, 1, 480, 640, 3) or x.dtype != np.uint8 for x in video.values()):
            raise ValueError("각 카메라에는 RGB 640×480 프레임이 필요합니다.")
        obs = {
            "video": video,
            "state": {"arm_1": arm[:, :, :3], "arm_2": arm[:, :, 4:6], "gripper": grip},
            "language": {self.language_key: observation["language"]["task"]},
        }
        action, info = self.policy.get_action(obs, options)
        parts = []
        for key, width in (("arm_1", 3), ("arm_2", 2), ("gripper", 1)):
            a = np.asarray(action[key], dtype=np.float32)
            if a.shape != (1, 16, width) or not np.isfinite(a).all():
                raise ValueError(f"잘못된 모델 액션 {key} {a.shape}")
            parts.append(a)
        held = np.repeat(arm[:, :, 3:4], 16, axis=1)
        return {"arm": np.concatenate([parts[0], held, parts[1]], axis=-1), "gripper": parts[2]}, info
