"""长创新高说明完整保留、换行和实际图片回归。"""
import io
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from matplotlib.figure import Figure
from PIL import Image, ImageDraw
from bots.elec_load import parser
from bots.elec_load.examples import LONG_WINTER_EXAMPLE
from bots.elec_load.renderer import render_elec_load_png
from bots.elec_load.text_panel import layout_panel, draw_panel, NO_START


class LongNoteTests(unittest.TestCase):
    def test_blank_retry_preserves_original_note(self):
        note = LONG_WINTER_EXAMPLE['note']
        success = Mock(choices=[Mock(finish_reason='stop', message=Mock(
            content=json.dumps(dict(LONG_WINTER_EXAMPLE, note=''))))])
        for finish in ('stop', 'length'):
            blank = Mock(choices=[Mock(finish_reason=finish, message=Mock(content='  \n'))])
            with patch.object(parser, 'OpenAI') as sdk:
                create = sdk.return_value.chat.completions.create
                create.side_effect = [blank, success]
                result = parser.parse_elec_load(note)
                self.assertEqual(result['note'], note)
                self.assertEqual(result['coal']['import_price'], '1324')
                first, second = create.call_args_list
                self.assertEqual(first.kwargs['messages'][1], second.kwargs['messages'][1])
                self.assertLessEqual(second.kwargs['timeout'], 20)

    def test_blank_retry_stops_and_respects_remaining_time(self):
        with patch.object(parser, 'OpenAI') as sdk, patch.object(parser, 'monotonic', side_effect=[0, 0, 56]):
            create = sdk.return_value.chat.completions.create
            create.side_effect = [Mock(choices=[]), Mock(choices=[Mock(
                finish_reason='stop', message=Mock(content=None))])]
            with self.assertRaisesRegex(ValueError, '连续两次'):
                parser.parse_elec_load('测试')
            self.assertEqual(create.call_count, 2)
            self.assertEqual(create.call_args.kwargs['timeout'], 4)

    def test_full_list_fits_without_lost_characters_or_orphan_parentheses(self):
        note = LONG_WINTER_EXAMPLE['note']
        layout = layout_panel(note, 1766, 50)
        self.assertEqual(''.join(layout['lines']).lstrip('　'), note)
        self.assertTrue(all(line[0] not in NO_START for line in layout['lines']))
        for name in ('西藏（11次）', '黑龙江（3次）', '新疆（8次）'):
            self.assertEqual(sum(line.count(name) for line in layout['lines']), note.count(name))
        measure = ImageDraw.Draw(Image.new('RGB', (1, 1)))
        self.assertTrue(all(measure.textlength(line, font=layout['font']) <= 1766-60 for line in layout['lines']))
        pixels = draw_panel(layout)
        self.assertEqual(pixels.dtype.name, 'uint8')
        self.assertLess(layout['positions'][-1]+layout['glyph_height'], layout['height'])
        longer = layout_panel(note*3, 1766, 50)
        self.assertGreater(longer['height'], layout['height']*2)
        self.assertEqual(''.join(longer['lines']).lstrip('　'), note*3)

    def test_original_note_replaces_model_omissions_and_stops_before_coal(self):
        note = LONG_WINTER_EXAMPLE['note']
        raw = '2026年12月21日。\n'+note+'\n电煤统计截至12月20日，电煤可用25天。'
        response = deepcopy(LONG_WINTER_EXAMPLE)
        response['note'] = ''
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=json.dumps(response, ensure_ascii=False)), finish_reason='stop')])
        with patch.object(parser, 'OpenAI', return_value=client):
            parsed = parser.parse_elec_load(raw)
        self.assertEqual(parsed['note'], note)
        self.assertEqual(parsed['winter_record_high_company'], '2')
        self.assertIn('note 必须返回空字符串', client.chat.completions.create.call_args.kwargs['messages'][0]['content'])
        self.assertEqual(parser.extract_record_note('普通负荷数据'), '')
        self.assertEqual(parser.extract_record_note('公司经营区及各省市创新高情况：\n'+note+'\n电煤相关情况\n25天'), note)

    def test_actual_long_poster_render_keeps_all_panels(self):
        original = Figure.savefig
        sizes = []
        def capture(figure, *args, **kwargs):
            target = io.BytesIO()
            original(figure, target, format='png', dpi=100)
            with Image.open(target) as image:
                sizes.append(image.size)
                image.verify()
        path = str(Path(__file__).resolve().parents[1]/'output'/'not_written.png')
        with patch.object(Figure, 'savefig', capture):
            render_elec_load_png(LONG_WINTER_EXAMPLE, path)
        self.assertEqual(sizes[0][0], 1920)
        self.assertGreater(sizes[0][1], 3300)


if __name__ == '__main__':
    unittest.main()
