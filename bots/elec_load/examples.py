"""用于本地回归的人工海报数据，不参与在线数据补全。"""
from copy import deepcopy
from .winter import WINTER_EXAMPLE

LONG_WINTER_EXAMPLE = deepcopy(WINTER_EXAMPLE)
LONG_WINTER_EXAMPLE.update(
    report_date='2026年12月21日', date_label='12月21日', next_date_label='12月22日',
    today_max_company='11.55', today_max_grid='14.35',
    winter_max_company='11.86', winter_max_grid='14.64',
    winter_record_high_company='2', winter_record_high_grid='2',
    prev_max_company='11.08', prev_max_grid='13.76',
    next_max_company='11.41', next_max_grid='14.16',
    note=(
        '今年度冬以来，公司经营区最大负荷累计2次创冬季新高;分省看，22个省级电网累计78次创冬季新高，'
        '其中冀北（2次）、河北（1次）、山西（3次）、山东（5次）、江苏（1次）、浙江（3次）、安徽（3次）、'
        '福建（1次）、湖北（1次）、湖南（1次）、江西（2次）、辽宁（2次）、吉林（1次）、黑龙江（3次）、'
        '蒙东（6次）、陕西（4次）、甘肃（7次）、宁夏（9次）、新疆（8次）、四川（3次）、重庆（1次）、西藏（11次），'
        '7个省级电网累计41次创历史新高，其中山西（3次）、吉林（1次）、黑龙江（3次）、甘肃（7次）、'
        '宁夏（8次）、新疆（8次）、西藏（11次）。'
    ),
)
LONG_WINTER_EXAMPLE['coal'].update(
    date_label='12月20日', available_days='25', available_days_change='-1',
    import_price='1324', import_price_change='+43', port_price='1061', port_price_change='/',
)
