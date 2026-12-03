"""验证没有画师槽位时画师串并入正面提示词的行为。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from comfyflow.workflows.slots import _merge_artist_into_prompt, apply_slots


def wf_with_text(text: str = "") -> dict:
    return {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": text}}}


class ArtistMergeTest(unittest.TestCase):
    def test_merges_when_no_artist_slot(self):
        wf = wf_with_text()
        apply_slots(wf, {"prompt": {"node": "1", "field": "text"}},
                    {"prompt": "1girl, seaside", "artist": "(@ask (askzy):1.2)"})
        self.assertEqual(wf["1"]["inputs"]["text"], "1girl, seaside, (@ask (askzy):1.2)")

    def test_does_not_duplicate_existing_artist(self):
        wf = wf_with_text()
        apply_slots(wf, {"prompt": {"node": "1", "field": "text"}},
                    {"prompt": "1girl, @ask (askzy), seaside", "artist": "(@ask (askzy):0.8)"})
        self.assertEqual(wf["1"]["inputs"]["text"], "1girl, @ask (askzy), seaside")

    def test_keeps_artist_slot_when_mapped(self):
        wf = {"1": {"class_type": "CR Prompt Text", "inputs": {"prompt": "1girl"}},
              "2": {"class_type": "CR Prompt Text", "inputs": {"prompt": "old artist"}}}
        slots = {"prompt": {"node": "1", "field": "prompt"},
                 "artist": {"node": "2", "field": "prompt"}}
        apply_slots(wf, slots, {"prompt": "1girl, seaside", "artist": "(@ask (askzy):1.2)"})
        self.assertEqual(wf["1"]["inputs"]["prompt"], "1girl, seaside")
        self.assertEqual(wf["2"]["inputs"]["prompt"], "(@ask (askzy):1.2)")

    def test_titled_artist_is_independent_of_trigger_text(self):
        from comfyflow.workflows.slots import _find_prompt_roles

        def text_node(title, prompt=""):
            return {"class_type": "CR Prompt Text", "_meta": {"title": title},
                    "inputs": {"prompt": prompt}}

        wf = {
            "1": text_node("简单描述提示词"),
            "2": text_node("画师串"),
            "3": text_node("触发词", "@fixed-lora"),
            "4": {"class_type": "JoinStringMulti", "inputs": {
                "string_1": ["2", 0], "string_2": ["1", 0], "string_3": ["3", 0],
            }},
            "5": {"class_type": "DanbooruText", "inputs": {"text": "@unrelated"}},
        }
        roles = _find_prompt_roles(wf)
        self.assertEqual((roles["main"], roles["artist"], roles["triggers"]), ("1", "2", "3"))
        slots = {"prompt": {"node": "1"}, "artist": {"node": "2"}, "trigger_words": {"node": "3"}}
        wf["2"]["inputs"]["prompt"] = "@wlop"
        values = {"prompt": "1girl, seaside", "artist": "@ask (askzy)", "artist_mode": "append"}
        apply_slots(wf, slots, values)
        apply_slots(wf, slots, values)
        self.assertEqual(wf["2"]["inputs"]["prompt"], "@wlop, @ask (askzy)")
        self.assertEqual(wf["3"]["inputs"]["prompt"], "@fixed-lora")
        self.assertEqual(wf["5"]["inputs"]["text"], "@unrelated")

    def test_empty_artist_leaves_prompt(self):
        wf = wf_with_text()
        apply_slots(wf, {"prompt": {"node": "1", "field": "text"}}, {"prompt": "1girl", "artist": ""})
        self.assertEqual(wf["1"]["inputs"]["text"], "1girl")

    def test_empty_prompt_becomes_artist(self):
        wf = wf_with_text()
        apply_slots(wf, {"prompt": {"node": "1", "field": "text"}}, {"prompt": "", "artist": "(@ask (askzy):1.2)"})
        self.assertEqual(wf["1"]["inputs"]["text"], "(@ask (askzy):1.2)")

    def test_helper_reports_merge_flag(self):
        self.assertEqual(_merge_artist_into_prompt("1girl", "(@a:1.0)"), ("1girl, (@a:1.0)", True))
        self.assertEqual(_merge_artist_into_prompt("1girl, @a", "(@a:1.0)"), ("1girl, @a", False))


if __name__ == "__main__":
    unittest.main()
