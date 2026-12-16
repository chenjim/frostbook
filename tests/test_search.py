"""搜索逻辑测试：子序列匹配算法（与前端 _isSubsequence 等价实现）。"""


def is_subsequence(text: str, pattern: str) -> bool:
    """判断 pattern 是否是 text 的子序列（顺序包含但不必连续）。
    
    例如：'aa' 是 'analysis' 的子序列（a...a），'abc' 是 'adbec' 的子序列。
    等价于前端 index.html 中的 _isSubsequence() 函数。
    """
    i = 0
    for ch in text:
        # JS 中 pattern[i] 越界得 undefined，与任何字符都不相等；这里用 None 等价模拟
        cur = pattern[i] if i < len(pattern) else None
        if ch == cur:
            i += 1
            if i == len(pattern):
                return True
    return i == len(pattern)


def test_subsequence_basic():
    """基础子序列匹配。"""
    assert is_subsequence("analysis", "aa") is True  # a...a
    assert is_subsequence("analysis", "ai") is True  # a...i
    assert is_subsequence("analysis", "as") is True  # a...s
    assert is_subsequence("analysis", "za") is False  # z 在 a 后面，顺序不对
    assert is_subsequence("analysis", "abc") is False  # 缺 b、c


def test_subsequence_empty():
    """边界：空串匹配。"""
    assert is_subsequence("analysis", "") is True  # 空 pattern 总匹配
    assert is_subsequence("", "") is True
    assert is_subsequence("", "a") is False


def test_subsequence_case_sensitive():
    """子序列匹配是大小写敏感的（前端会统一 toLowerCase）。"""
    assert is_subsequence("Analysis", "aa") is False  # A ≠ a（前端已统一小写）
    assert is_subsequence("analysis", "AA") is False
    assert is_subsequence("analysis", "aa") is True


def test_subsequence_domain_examples():
    """实际域名示例（用户诉求：aa 匹配 artificialanalysis.ai）。"""
    # artificialanalysis.ai 提取域名 → artificialanalysis
    domain = "artificialanalysis"
    assert is_subsequence(domain, "aa") is True  # a(0) + a(9)
    assert is_subsequence(domain, "ai") is True  # a(0) + i(5)
    assert is_subsequence(domain, "al") is True  # a(0) + l(12)
    assert is_subsequence(domain, "xyz") is False
    
    # github.com
    assert is_subsequence("github", "gh") is True
    assert is_subsequence("github", "gi") is True
    assert is_subsequence("github", "gth") is True
    assert is_subsequence("github", "hg") is False  # h 在 g 后面


def test_subsequence_full_match():
    """完整匹配（pattern == text）。"""
    assert is_subsequence("abc", "abc") is True
    assert is_subsequence("abc", "abcd") is False


def test_subsequence_single_char():
    """单字符 pattern。"""
    assert is_subsequence("analysis", "a") is True
    assert is_subsequence("analysis", "z") is False
    assert is_subsequence("analysis", "s") is True
