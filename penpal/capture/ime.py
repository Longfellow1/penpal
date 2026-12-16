"""Drop the raw pinyin an input method leaves in typed text (caller requirement R09).

Keystroke capture sees the letters typed into a pinyin IME before they are converted, so a chunk
reads "jiansuojiekou检索接口". The pinyin is noise: it is not what the user wrote, and it makes
gibberish searchable. A run of lowercase letters is dropped only when it splits completely into
pinyin syllables (at least two) and is followed straight away by at least as many Chinese
characters, so English words and identifiers stay.
"""
from __future__ import annotations

import re
from functools import lru_cache

_SYLLABLES = frozenset("""
a ai an ang ao ba bai ban bang bao bei ben beng bi bian biao bie bin bing bo bu ca cai can cang cao ce cen
ceng cha chai chan chang chao che chen cheng chi chong chou chu chua chuai chuan chuang chui chun chuo ci
cong cou cu cuan cui cun cuo da dai dan dang dao de dei den deng di dia dian diao die ding diu dong dou du
duan dui dun duo e ei en eng er fa fan fang fei fen feng fo fou fu ga gai gan gang gao ge gei gen geng gong
gou gu gua guai guan guang gui gun guo ha hai han hang hao he hei hen heng hong hou hu hua huai huan huang
hui hun huo ji jia jian jiang jiao jie jin jing jiong jiu ju juan jue jun ka kai kan kang kao ke kei ken
keng kong kou ku kua kuai kuan kuang kui kun kuo la lai lan lang lao le lei leng li lia lian liang liao lie
lin ling liu lo long lou lu luan lun luo lv lve ma mai man mang mao me mei men meng mi mian miao mie min
ming miu mo mou mu na nai nan nang nao ne nei nen neng ni nian niang niao nie nin ning niu nong nou nu nuan
nuo nv nve o ou pa pai pan pang pao pei pen peng pi pian piao pie pin ping po pou pu qi qia qian qiang qiao
qie qin qing qiong qiu qu quan que qun ran rang rao re ren reng ri rong rou ru rua ruan rui run ruo sa sai
san sang sao se sen seng sha shai shan shang shao she shei shen sheng shi shou shu shua shuai shuan shuang
shui shun shuo si song sou su suan sui sun suo ta tai tan tang tao te teng ti tian tiao tie ting tong tou
tu tuan tui tun tuo wa wai wan wang wei wen weng wo wu xi xia xian xiang xiao xie xin xing xiong xiu xu
xuan xue xun ya yan yang yao ye yi yin ying yo yong you yu yuan yue yun za zai zan zang zao ze zei zen zeng
zha zhai zhan zhang zhao zhe zhei zhen zheng zhi zhong zhou zhu zhua zhuai zhuan zhuang zhui zhun zhuo zi
zong zou zu zuan zui zun zuo
""".split())
_LONGEST = max(map(len, _SYLLABLES))
_MIN_SYLLABLES = 2
# letters (optionally split by the IME's apostrophe or spaces) right before a run of Chinese characters
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9_])([a-z]+(?:['\s][a-z]+)*)\s?([一-鿿]+)")


@lru_cache(maxsize=4096)
def syllable_count(letters: str) -> int:
    """Fewest pinyin syllables that spell `letters` exactly, or 0 when they cannot."""
    best = [0] + [-1] * len(letters)
    for end in range(1, len(letters) + 1):
        for size in range(1, min(_LONGEST, end) + 1):
            prev = best[end - size]
            if prev >= 0 and letters[end - size:end] in _SYLLABLES and (best[end] < 0 or prev + 1 < best[end]):
                best[end] = prev + 1
    return max(best[-1], 0)


def strip_ime_pinyin(text: str | None) -> str | None:
    """`text` without pinyin that an IME left in front of the Chinese it produced."""
    if not text:
        return text

    def drop(match: re.Match) -> str:
        chinese = match.group(2)
        # the IME's apostrophe or a space marks a syllable boundary (xi'an), so count each part
        counts = [syllable_count(part) for part in re.split(r"['\s]+", match.group(1))]
        n = 0 if 0 in counts else sum(counts)
        if _MIN_SYLLABLES <= n <= len(chinese):  # n syllables convert to n characters
            return chinese
        return match.group(0)

    return _CANDIDATE.sub(drop, text)
