"""TAIFEX customer margin of the index futures TX, MTX and TMF, one row per revision.

TAIFEX publishes only the amounts in force
(https://www.taifex.com.tw/cht/5/indexMarging) and offers no history download,
so this table is compiled from its notices: each row is one product's
customer initial and maintenance margin, NTD per contract, as the cited
notice, or the press release or list attached to it, gives them. Some older
notices are scanned and were read by OCR. Day-trade reductions are not
modelled.

A row's date is the notice's effective date: the revision applies "after the
(regular) trading session ends" that day, and when the market is closed on
it, after the regular session of the next trading day (台期結字第1130302147號,
https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(37).pdf, whose
2024-10-31 effective date was a typhoon closure). So a row takes effect at the
regular close of the first XTAIFEX session on or after its date, and governs
every session from the next trading day's first on: its night session, or
before night sessions existed its day session. TMF's first row is its
listing-day amounts, in force from the listing day's first session, the night
session before it included.

Coverage starts at the first revision with a source: 2004-09-30 for TX and
MTX, the 2024-07-29 listing for TMF. The amounts in force before 2004-09-30
are known only as the prior column of that notice, with no start date, so
they are left out and a run on earlier bars is refused. A new revision is one
new row per product.

Effective instants come from the trading calendar, which needs the
``calendars`` extra, so a schedule is built on first use rather than on import.
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import cache

from librae.core.margin import MarginSpec, MarginTerms

# Products whose first row is their listing day rather than a revision.
_LISTINGS = {"TMF": "2024-07-29"}

# (effective date, product, initial, maintenance, source)
# fmt: off
_REVISIONS: tuple[tuple[str, str, int, int, str], ...] = (
    ("2004-09-30", "TX", 105_000, 81_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/3新聞稿.doc"),
    ("2005-04-18", "TX", 90_000, 69_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/940415-保證金調整新聞稿.doc"),
    ("2006-04-20", "TX", 120_000, 92_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/950420-公告-調保證金.doc"),
    ("2006-06-06", "TX", 105_000, 81_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09500051840稿轉函.doc"),
    ("2007-02-09", "TX", 90_000, 69_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09600011970稿轉函-保證金調整.doc"),
    ("2007-07-30", "TX", 120_000, 92_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/新聞稿-960727-調整保證金.doc"),
    ("2007-08-03", "TX", 150_000, 115_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/新聞稿-960802.doc"),
    ("2007-08-22", "TX", 195_000, 150_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/960821新聞稿.doc"),
    ("2007-10-09", "TX", 165_000, 127_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09600087910稿轉函.doc"),
    ("2007-10-30", "TX", 150_000, 115_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/961029新聞稿.doc"),
    ("2007-11-26", "TX", 135_000, 104_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/961126-09600107300公告.doc"),
    ("2007-12-12", "TX", 111_000, 86_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/961212-09600112650稿轉函.doc"),
    ("2008-02-18", "TX", 132_000, 102_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/970215新聞稿.doc"),
    ("2008-05-13", "TX", 111_000, 86_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/970512新聞稿.doc"),
    ("2008-06-13", "TX", 100_000, 77_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09700055220稿轉函.pdf"),
    ("2008-06-20", "TX", 87_000, 67_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/970619新聞稿.doc"),
    ("2008-12-11", "TX", 110_000, 84_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09700123670函.pdf"),
    ("2009-02-06", "TX", 86_000, 66_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800011330公告函.pdf"),
    ("2009-05-05", "TX", 114_000, 87_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800048050函.pdf"),
    ("2009-06-19", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800067520稿轉函.doc"),
    ("2009-08-24", "TX", 77_000, 59_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800091090函.pdf"),
    ("2010-08-26", "TX", 64_000, 49_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09900096660函.pdf"),
    ("2011-08-23", "TX", 75_000, 57_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告0040_001.pdf"),
    ("2011-09-08", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(3).pdf"),
    ("2012-01-18", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/2164_001.pdf"),
    ("2012-01-31", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/3945_001.pdf"),
    ("2013-02-06", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告.pdf"),
    ("2013-02-19", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告1020218.pdf"),
    ("2014-01-27", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/103年春節調高保證金市場公告.pdf"),
    ("2014-02-06", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20140205調整保證金公告(1).pdf"),
    ("2015-02-13", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10403001720號.pdf"),
    ("2015-02-25", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10403001901號函.pdf"),
    ("2016-02-03", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10503001141號.pdf"),
    ("2016-02-16", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10503001590號函.pdf"),
    ("2017-01-24", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/106年春節調高保證金.pdf"),
    ("2017-02-03", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金公告.pdf"),
    ("2018-02-12", "TX", 92_000, 71_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/107年春節調高保證金公告函稿(副本_本公司網站)(2).pdf"),
    ("2018-02-22", "TX", 83_000, 64_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10703001500號函.pdf"),
    ("2018-10-15", "TX", 96_000, 74_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20181012公告_保證金調整.pdf"),
    ("2019-01-30", "TX", 107_000, 82_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告1080129.pdf"),
    ("2019-02-12", "TX", 96_000, 74_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10803001090號.pdf"),
    ("2019-02-20", "TX", 107_000, 82_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告-本公司網站(51).pdf"),
    ("2019-07-08", "TX", 94_000, 72_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(9).pdf"),
    ("2019-10-02", "TX", 103_000, 79_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(11).pdf"),
    ("2019-10-21", "TX", 91_000, 70_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/3095_001.pdf"),
    ("2020-01-20", "TX", 100_000, 77_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/新聞稿_春節調整_0117.pdf"),
    ("2020-01-31", "TX", 110_000, 84_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0130保證金調整(4).pdf"),
    ("2020-03-13", "TX", 122_000, 94_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0312公告保證金調整.pdf"),
    ("2020-03-17", "TX", 134_000, 103_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(67).pdf"),
    ("2020-03-20", "TX", 148_000, 113_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0319指數類商品保證金公告.pdf"),
    ("2020-11-13", "TX", 133_000, 102_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20201112.pdf"),
    ("2021-01-07", "TX", 150_000, 115_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1100300014號.pdf"),
    ("2021-02-05", "TX", 167_000, 128_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1100300123號.pdf"),
    ("2021-05-19", "TX", 184_000, 141_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告20210518.pdf"),
    ("2022-01-26", "TX", 203_000, 156_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告抄本(3).pdf"),
    ("2022-02-08", "TX", 184_000, 141_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1110300177號.pdf"),
    ("2023-01-17", "TX", 203_000, 156_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20230116保證金調整公告.pdf"),
    ("2023-01-31", "TX", 184_000, 141_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20230130保證金調整公告.pdf"),
    ("2023-07-28", "TX", 167_000, 128_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20230727保證金調降(公告).pdf"),
    ("2024-02-05", "TX", 184_000, 141_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130202保證金調整公告.pdf"),
    ("2024-02-16", "TX", 167_000, 128_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20240215保證金回調公告.pdf"),
    ("2024-03-07", "TX", 179_000, 137_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告抄本(5).pdf"),
    ("2024-05-03", "TX", 198_000, 152_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告函(12).pdf"),
    ("2024-05-17", "TX", 218_000, 167_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20240516保證金調整公告.pdf"),
    ("2024-06-25", "TX", 241_000, 185_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130624保證金調整公告.pdf"),
    ("2024-08-09", "TX", 265_000, 203_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130808保證金調整公告.pdf"),
    ("2024-08-22", "TX", 292_000, 224_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130821保證金調整公告.pdf"),
    ("2024-09-27", "TX", 322_000, 247_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130926保證金調整公告.pdf"),
    ("2024-10-31", "TX", 338_000, 259_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(37).pdf"),
    ("2024-11-13", "TX", 322_000, 247_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1131112保證金調整公告(1).pdf"),
    ("2025-01-22", "TX", 354_000, 272_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140121春節調高保證金公告.pdf"),
    ("2025-02-06", "TX", 322_000, 247_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(39).pdf"),
    ("2025-03-25", "TX", 307_000, 235_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140324保證金調整公告.pdf"),
    ("2025-04-09", "TX", 338_000, 259_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140408保證金調整公告.pdf"),
    ("2025-04-16", "TX", 356_000, 273_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20250415保證金調整公告.pdf"),
    ("2025-05-21", "TX", 374_000, 287_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(12).pdf"),
    ("2025-06-16", "TX", 357_000, 274_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(13).pdf"),
    ("2025-07-23", "TX", 339_000, 260_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20250722保證金調整公告.pdf"),
    ("2025-08-07", "TX", 306_000, 234_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1140301573函(0806).pdf"),
    ("2025-10-23", "TX", 322_000, 247_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20251022保證金調整公告.pdf.pdf"),
    ("2025-11-04", "TX", 338_000, 259_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11403021801號.pdf"),
    ("2025-12-31", "TX", 356_000, 273_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(抄本)-1.pdf"),
    ("2026-01-27", "TX", 374_000, 287_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503001931號.pdf"),
    ("2026-02-11", "TX", 412_000, 316_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0210保證金調整公告.pdf"),
    ("2026-02-24", "TX", 374_000, 287_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20260223春節保證金回調公告.pdf"),
    ("2026-02-26", "TX", 412_000, 316_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20260225保證金調整公告.pdf"),
    ("2026-03-11", "TX", 454_000, 348_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告20260310.pdf"),
    ("2026-04-01", "TX", 477_000, 366_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503006391號函.pdf"),
    ("2026-04-22", "TX", 526_000, 403_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告(3).pdf"),
    ("2026-05-27", "TX", 578_000, 443_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503010111號.pdf"),
    ("2026-06-18", "TX", 636_000, 488_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503012891號.pdf"),
    ("2026-08-12", "TX", 701_000, 538_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告20260811.pdf"),
    ("2004-09-30", "MTX", 27_000, 21_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/3新聞稿.doc"),
    ("2005-04-18", "MTX", 23_000, 18_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/940415-保證金調整新聞稿.doc"),
    ("2006-04-20", "MTX", 30_000, 23_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/950420-公告-調保證金.doc"),
    ("2006-06-06", "MTX", 27_000, 21_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09500051840稿轉函.doc"),
    ("2007-02-09", "MTX", 23_000, 18_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09600011970稿轉函-保證金調整.doc"),
    ("2007-07-30", "MTX", 30_000, 23_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/新聞稿-960727-調整保證金.doc"),
    ("2007-08-03", "MTX", 38_000, 29_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/新聞稿-960802.doc"),
    ("2007-08-22", "MTX", 49_000, 38_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/960821新聞稿.doc"),
    ("2007-10-09", "MTX", 41_250, 31_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09600087910稿轉函.doc"),
    ("2007-10-30", "MTX", 38_000, 29_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/961029新聞稿.doc"),
    ("2007-11-26", "MTX", 34_000, 26_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/961126-09600107300公告.doc"),
    ("2007-12-12", "MTX", 27_750, 21_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/961212-09600112650稿轉函.doc"),
    ("2008-02-18", "MTX", 33_000, 25_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/970215新聞稿.doc"),
    ("2008-05-13", "MTX", 27_750, 21_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/970512新聞稿.doc"),
    ("2008-06-13", "MTX", 25_000, 19_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09700055220稿轉函.pdf"),
    ("2008-06-20", "MTX", 21_750, 16_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/970619新聞稿.doc"),
    ("2008-12-11", "MTX", 27_500, 21_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09700123670函.pdf"),
    ("2009-02-06", "MTX", 21_500, 16_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800011330公告函.pdf"),
    ("2009-05-05", "MTX", 28_500, 21_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800048050函.pdf"),
    ("2009-06-19", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800067520稿轉函.doc"),
    ("2009-08-24", "MTX", 19_250, 14_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09800091090函.pdf"),
    ("2010-08-26", "MTX", 16_000, 12_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/09900096660函.pdf"),
    ("2011-08-23", "MTX", 18_750, 14_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告0040_001.pdf"),
    ("2011-09-08", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/05_1000907新聞稿_40110-40090_(1).pdf"),
    ("2012-01-18", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/2164_001.pdf"),
    ("2012-01-31", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/3945_001.pdf"),
    ("2013-02-06", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告.pdf"),
    ("2013-02-19", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告1020218.pdf"),
    ("2014-01-27", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/103年春節調高保證金市場公告.pdf"),
    ("2014-02-06", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20140205調整保證金公告(1).pdf"),
    ("2015-02-13", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10403001720號.pdf"),
    ("2015-02-25", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10403001901號函.pdf"),
    ("2016-02-03", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10503001141號.pdf"),
    ("2016-02-16", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10503001590號函.pdf"),
    ("2017-01-24", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/106年春節調高保證金.pdf"),
    ("2017-02-03", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金公告.pdf"),
    ("2018-02-12", "MTX", 23_000, 17_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/107年春節調高保證金公告函稿(副本_本公司網站)(2).pdf"),
    ("2018-02-22", "MTX", 20_750, 16_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10703001500號函.pdf"),
    ("2018-10-15", "MTX", 24_000, 18_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20181012公告_保證金調整.pdf"),
    ("2019-01-30", "MTX", 26_750, 20_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告1080129.pdf"),
    ("2019-02-12", "MTX", 24_000, 18_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第10803001090號.pdf"),
    ("2019-02-20", "MTX", 26_750, 20_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告-本公司網站(51).pdf"),
    ("2019-07-08", "MTX", 23_500, 18_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(9).pdf"),
    ("2019-10-02", "MTX", 25_750, 19_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(11).pdf"),
    ("2019-10-21", "MTX", 22_750, 17_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/3095_001.pdf"),
    ("2020-01-20", "MTX", 25_000, 19_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/新聞稿_春節調整_0117.pdf"),
    ("2020-01-31", "MTX", 27_500, 21_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0130保證金調整(4).pdf"),
    ("2020-03-13", "MTX", 30_500, 23_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0312公告保證金調整.pdf"),
    ("2020-03-17", "MTX", 33_500, 25_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(67).pdf"),
    ("2020-03-20", "MTX", 37_000, 28_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0319指數類商品保證金公告.pdf"),
    ("2020-11-13", "MTX", 33_250, 25_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20201112.pdf"),
    ("2021-01-07", "MTX", 37_500, 28_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1100300014號.pdf"),
    ("2021-02-05", "MTX", 41_750, 32_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1100300123號.pdf"),
    ("2021-05-19", "MTX", 46_000, 35_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告20210518.pdf"),
    ("2022-01-26", "MTX", 50_750, 39_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告抄本(3).pdf"),
    ("2022-02-08", "MTX", 46_000, 35_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1110300177號.pdf"),
    ("2023-01-17", "MTX", 50_750, 39_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20230116保證金調整公告.pdf"),
    ("2023-01-31", "MTX", 46_000, 35_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20230130保證金調整公告.pdf"),
    ("2023-07-28", "MTX", 41_750, 32_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20230727保證金調降(公告).pdf"),
    ("2024-02-05", "MTX", 46_000, 35_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130202保證金調整公告.pdf"),
    ("2024-02-16", "MTX", 41_750, 32_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20240215保證金回調公告.pdf"),
    ("2024-03-07", "MTX", 44_750, 34_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告抄本(5).pdf"),
    ("2024-05-03", "MTX", 49_500, 38_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告函(12).pdf"),
    ("2024-05-17", "MTX", 54_500, 41_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20240516保證金調整公告.pdf"),
    ("2024-06-25", "MTX", 60_250, 46_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130624保證金調整公告.pdf"),
    ("2024-08-09", "MTX", 66_250, 50_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130808保證金調整公告.pdf"),
    ("2024-08-22", "MTX", 73_000, 56_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130821保證金調整公告.pdf"),
    ("2024-09-27", "MTX", 80_500, 61_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130926保證金調整公告.pdf"),
    ("2024-10-31", "MTX", 84_500, 64_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(37).pdf"),
    ("2024-11-13", "MTX", 80_500, 61_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1131112保證金調整公告(1).pdf"),
    ("2025-01-22", "MTX", 88_500, 68_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140121春節調高保證金公告.pdf"),
    ("2025-02-06", "MTX", 80_500, 61_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(39).pdf"),
    ("2025-03-25", "MTX", 76_750, 58_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140324保證金調整公告.pdf"),
    ("2025-04-09", "MTX", 84_500, 64_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140408保證金調整公告.pdf"),
    ("2025-04-16", "MTX", 89_000, 68_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20250415保證金調整公告.pdf"),
    ("2025-05-21", "MTX", 93_500, 71_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(12).pdf"),
    ("2025-06-16", "MTX", 89_250, 68_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(13).pdf"),
    ("2025-07-23", "MTX", 84_750, 65_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20250722保證金調整公告.pdf"),
    ("2025-08-07", "MTX", 76_500, 58_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1140301573函(0806).pdf"),
    ("2025-10-23", "MTX", 80_500, 61_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20251022保證金調整公告.pdf.pdf"),
    ("2025-11-04", "MTX", 84_500, 64_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11403021801號.pdf"),
    ("2025-12-31", "MTX", 89_000, 68_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(抄本)-1.pdf"),
    ("2026-01-27", "MTX", 93_500, 71_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503001931號.pdf"),
    ("2026-02-11", "MTX", 103_000, 79_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0210保證金調整公告.pdf"),
    ("2026-02-24", "MTX", 93_500, 71_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20260223春節保證金回調公告.pdf"),
    ("2026-02-26", "MTX", 103_000, 79_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20260225保證金調整公告.pdf"),
    ("2026-03-11", "MTX", 113_500, 87_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告20260310.pdf"),
    ("2026-04-01", "MTX", 119_250, 91_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503006391號函.pdf"),
    ("2026-04-22", "MTX", 131_500, 100_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告(3).pdf"),
    ("2026-05-27", "MTX", 144_500, 110_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503010111號.pdf"),
    ("2026-06-18", "MTX", 159_000, 122_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503012891號.pdf"),
    ("2026-08-12", "MTX", 175_250, 134_500, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告20260811.pdf"),
    ("2024-07-29", "TMF", 12_050, 9_250, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1130301321號.pdf"),
    ("2024-08-09", "TMF", 13_250, 10_150, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130808保證金調整公告.pdf"),
    ("2024-08-22", "TMF", 14_600, 11_200, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130821保證金調整公告.pdf"),
    ("2024-09-27", "TMF", 16_100, 12_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1130926保證金調整公告.pdf"),
    ("2024-10-31", "TMF", 16_900, 12_950, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(37).pdf"),
    ("2024-11-13", "TMF", 16_100, 12_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1131112保證金調整公告(1).pdf"),
    ("2025-01-22", "TMF", 17_700, 13_600, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140121春節調高保證金公告.pdf"),
    ("2025-02-06", "TMF", 16_100, 12_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(39).pdf"),
    ("2025-03-25", "TMF", 15_350, 11_750, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140324保證金調整公告.pdf"),
    ("2025-04-09", "TMF", 16_900, 12_950, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/1140408保證金調整公告.pdf"),
    ("2025-04-16", "TMF", 17_800, 13_650, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20250415保證金調整公告.pdf"),
    ("2025-05-21", "TMF", 18_700, 14_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(12).pdf"),
    ("2025-06-16", "TMF", 17_850, 13_700, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告稿(13).pdf"),
    ("2025-07-23", "TMF", 16_950, 13_000, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20250722保證金調整公告.pdf"),
    ("2025-08-07", "TMF", 15_300, 11_700, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第1140301573函(0806).pdf"),
    ("2025-10-23", "TMF", 16_100, 12_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20251022保證金調整公告.pdf.pdf"),
    ("2025-11-04", "TMF", 16_900, 12_950, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11403021801號.pdf"),
    ("2025-12-31", "TMF", 17_800, 13_650, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告(抄本)-1.pdf"),
    ("2026-01-27", "TMF", 18_700, 14_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503001931號.pdf"),
    ("2026-02-11", "TMF", 20_600, 15_800, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/0210保證金調整公告.pdf"),
    ("2026-02-24", "TMF", 18_700, 14_350, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20260223春節保證金回調公告.pdf"),
    ("2026-02-26", "TMF", 20_600, 15_800, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/20260225保證金調整公告.pdf"),
    ("2026-03-11", "TMF", 22_700, 17_400, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告20260310.pdf"),
    ("2026-04-01", "TMF", 23_850, 18_300, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503006391號函.pdf"),
    ("2026-04-22", "TMF", 26_300, 20_150, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/保證金調整公告(3).pdf"),
    ("2026-05-27", "TMF", 28_900, 22_150, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503010111號.pdf"),
    ("2026-06-18", "TMF", 31_800, 24_400, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/台期結字第11503012891號.pdf"),
    ("2026-08-12", "TMF", 35_050, 26_900, "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/公告20260811.pdf"),
)
# fmt: on

_CALENDAR = "XTAIFEX"


@cache
def taifex_index_margin(product: str) -> MarginSpec:
    """TAIFEX's per-contract margin schedule of ``product`` (TX, MTX or TMF)."""
    from librae.core.trading_calendar import session_bounds, sessions_in_range

    rows = [row for row in _REVISIONS if row[1] == product]
    if not rows:
        raise KeyError(f"no TAIFEX margin schedule for product {product!r}")
    first = date.fromisoformat(rows[0][0])
    # Room past the last row for a closure postponing it.
    sessions = sessions_in_range(
        first, date.fromisoformat(rows[-1][0]) + timedelta(days=30), _CALENDAR
    )
    terms = []
    for day, _product, initial, maintenance, _source in rows:
        effective = date.fromisoformat(day)
        if _LISTINGS.get(product) == day:
            effective_at = session_bounds(effective, _CALENDAR)[0]
        else:
            trading_day = next(session for session in sessions if session >= effective)
            effective_at = session_bounds(trading_day, _CALENDAR, session_mode="regular")[1]
        terms.append(
            MarginTerms(
                effective_at=effective_at.to_pydatetime(),
                initial=float(initial),
                maintenance=float(maintenance),
            )
        )
    return MarginSpec(basis="per_contract", terms=tuple(terms))
