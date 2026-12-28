"""用同一套 Pillow 字体测量和绘制说明，避免逐字创建 Matplotlib 对象。"""
from functools import lru_cache
import re
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .renderer import FONT_B, FONT_H

NO_START = set('，。！？、；：）》」』”’,.!?;:)]}')
NO_END = set('（《「『“‘([{')
# 尽量让“黑龙江（3次）”这样的省名及次数保持在同一行。
TOKENS = re.compile(r'[\u4e00-\u9fff]{2,5}\s*[（(]\s*\d+\s*次\s*[）)]|\d+(?:\.\d+)?|.', re.DOTALL)


@lru_cache(maxsize=8)
def _font(size):
    for path in (FONT_B, FONT_H):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    raise ValueError('缺少预警日报中文粗体字体，请检查 fonts 目录')


def layout_panel(text, width, font_px, pad=40, vertical_pad=30, indent=True):
    """不删字、不概括；保留原有换段，只有显示时添加首行缩进。"""
    text = str(text) if text and str(text).strip() else '/'
    font = _font(font_px)
    draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    available = width-2*pad
    lines, paragraph_ends = [], set()
    for paragraph in text.splitlines():
        if not paragraph.strip():
            if lines:
                paragraph_ends.add(len(lines)-1)
            continue
        current = '　　' if indent else ''
        tokens = []
        for token in TOKENS.findall(paragraph):
            if token[0] in NO_START and tokens:
                tokens[-1] += token
            else:
                tokens.append(token)
        for token in tokens:
            # 极长 token 仅在超过整行时拆字；正常的省名及次数作为整体换行。
            pieces = list(token) if draw.textlength(token, font=font)>available else [token]
            for piece in pieces:
                combined = current+piece
                if draw.textlength(combined,font=font)<=available or not current.strip():
                    current=combined
                    continue
                if piece[0] in NO_START and draw.textlength(combined,font=font)<=available+pad/2:
                    current=combined
                    continue
                if piece[0] in NO_START and len(current)>1:
                    lines.append(current[:-1]);current=current[-1]+piece
                    continue
                if current[-1:] in NO_END:
                    lines.append(current[:-1]);current=current[-1]+piece
                else:
                    lines.append(current);current=piece
        lines.append(current)
        paragraph_ends.add(len(lines)-1)
    glyph_h=max(font_px,max(draw.textbbox((0,0),line or '国',font=font)[3]-draw.textbbox((0,0),line or '国',font=font)[1] for line in lines))
    line_height=glyph_h+14
    positions=[];y=vertical_pad
    for i,line in enumerate(lines):
        positions.append(y)
        y+=line_height
        if i in paragraph_ends and i<len(lines)-1:
            y+=18
    height=y-14+vertical_pad
    return {'font':font,'lines':lines,'positions':positions,'height':height,
            'width':width,'pad':pad,'glyph_height':glyph_h,
            'paragraph_ends':paragraph_ends}


def draw_panel(layout, foreground='#00524F', background='#FFFFFF', justify=False):
    image=Image.new('RGBA',(layout['width'],layout['height']),background)
    draw=ImageDraw.Draw(image)
    for i,(line,y) in enumerate(zip(layout['lines'],layout['positions'])):
        # 段落末行左对齐；其余行均匀分配字间距，首行两字缩进保持不变。
        indent = line[:len(line)-len(line.lstrip('　'))]
        content = line[len(indent):]
        units = re.findall(r'\d+(?:\.\d+)?|.', content)
        extra = layout['width']-2*layout['pad']-draw.textlength(line,font=layout['font'])
        if not justify or i in layout['paragraph_ends'] or len(units)<2 or extra<0:
            draw.text((layout['pad'],y),line,font=layout['font'],fill=foreground,anchor='lt')
            continue
        # 同行共用基线，避免把顿号、逗号等短字形提到汉字顶部。
        baseline = y - draw.textbbox((0, 0), line, font=layout['font'], anchor='ls')[1]
        prefix = indent
        gap = extra/(len(units)-1)
        for j,unit in enumerate(units):
            x = layout['pad']+draw.textlength(prefix,font=layout['font'])+j*gap
            draw.text((x,baseline),unit,font=layout['font'],fill=foreground,anchor='ls')
            prefix += unit
    return np.asarray(image)  # uint8，避免将大块正文转换为 float64 后占用额外内存。
