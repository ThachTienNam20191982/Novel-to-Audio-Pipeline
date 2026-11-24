import os
import re
import fitz  # PyMuPDF
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import config

# =============================================================================
# CONFIG
# =============================================================================

INPUT_DIR  = config.RAW_DIR
OUTPUT_DIR = config.TRANSLATE_DIR
LOG_DIR    = config.LOG_DIR
LOG_FILE   = os.path.join(LOG_DIR, "TextExtractor_log.log")

# Giá trị nằm trong config.py, mục "TextExtractor.py — CONFIG"
MIN_WORD_COUNT      = config.TEXTEXTRACT_MIN_WORD_COUNT
ANOMALY_THRESHOLD   = config.TEXTEXTRACT_ANOMALY_THRESHOLD

# --- Khôi phục đoạn văn: nối các dòng bị PDF ngắt do hết khổ chữ -------------
# Các giá trị này (tuỳ chọn) có thể đặt trong config.py; không đặt thì dùng mặc định.
JOIN_SOFT_WRAPS     = getattr(config, "TEXTEXTRACT_JOIN_SOFT_WRAPS", True)   # False = giữ cách xuất cũ (mỗi dòng PDF 1 dòng)
JOIN_TIEBREAK       = getattr(config, "TEXTEXTRACT_JOIN_TIEBREAK", True)     # xem chú thích ở hàm _decide
PARAGRAPH_SEP       = getattr(config, "TEXTEXTRACT_PARAGRAPH_SEP", "\n")     # "\n" = mỗi đoạn 1 dòng; "\n\n" = có dòng trống giữa các đoạn
RIGHT_EDGE_OVERRIDE = getattr(config, "TEXTEXTRACT_RIGHT_EDGE", None)        # lề phải khổ chữ (pt) nếu muốn ép tay; None = tự ước lượng
EDGE_SAMPLE_SIZE    = getattr(config, "TEXTEXTRACT_EDGE_SAMPLE", 40)         # số chương lấy mẫu để ước lượng lề phải
OVERWRITE           = getattr(config, "TEXTEXTRACT_OVERWRITE", False)        # True = ghi đè .txt đã có (cần khi muốn trích lại bằng cách mới)

# =============================================================================
# BOOTSTRAP
# =============================================================================

def _bootstrap():
    for d in (OUTPUT_DIR, LOG_DIR):
        os.makedirs(d, exist_ok=True)

# =============================================================================
# LOGGER  — file: full detail | terminal: silent trong lúc chạy
# =============================================================================

def _setup_logger() -> logging.Logger:
    logger = logging.getLogger("TextExtractor")
    logger.setLevel(logging.DEBUG)

    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(
        "%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    ))
    logger.addHandler(fh)
    return logger

# =============================================================================
# PDF EXTRACTION
# =============================================================================

def _extract_text_plain(pdf_path: str) -> str:
    """Cách cũ: mỗi dòng nhìn thấy trong PDF thành 1 dòng .txt (dùng làm phương án dự phòng)."""
    doc = fitz.open(pdf_path)
    pages = [page.get_text("text").strip() for page in doc]
    doc.close()
    return "\n\n".join(pages)


# ---- Khôi phục đoạn văn bằng toạ độ chữ ---------------------------------------
# Trình duyệt ngắt dòng "tham lam": chỉ ngắt khi TỪ KẾ TIẾP KHÔNG CÒN VỪA khổ chữ.
# Với 2 dòng liên tiếp A, B: nếu  x1(A) + dấu cách + bề rộng từ đầu của B <= lề phải
# thì từ đó lẽ ra còn nhét vừa vào A  =>  xuống dòng THẬT (hết đoạn). Ngược lại là
# ngắt do hết khổ -> nối B vào A. Thêm các tín hiệu phụ: khoảng cách đoạn, thụt đầu
# dòng, cỡ chữ tiêu đề. Chi tiết và số liệu kiểm chứng: xem phần giải thích kèm file.
HEADING_RATIO   = 1.15   # cỡ chữ > thân bài * 1.15 => tiêu đề, luôn tách riêng
GAP_RATIO       = 1.30   # khoảng cách dòng > 1.30 * khoảng cách dòng thường => hết đoạn
INDENT_EM       = 0.9    # dòng sau thụt vào hơn dòng trước 0.9em => đầu đoạn mới
SPACE_EM        = 0.27   # độ rộng dấu cách ước lượng (em)
FIT_TOL_PT      = -0.4   # chỉ coi từ kế tiếp là 'còn vừa' khi dư chỗ rõ ràng (>0.4pt); sát lề => mơ hồ
TIEBREAK        = JOIN_TIEBREAK   # vùng mơ hồ: dòng trước kết thúc câu + dòng sau mở câu mới => xuống dòng thật

END_RE   = re.compile(r"[.!?…。！？][\"”’»)\]」』]*$")
COLON_RE = re.compile(r":[\"”’»)\]」』]*$")
OPEN_RE  = re.compile(r"^[\"“‘«(\[「『\-–—]*[A-ZÀ-ỸĐ0-9]|^[\"“‘«「『]")


@dataclass
class Ln:
    page: int
    x0: float
    x1: float
    base: float
    size: float
    text: str
    fw: float          # bề rộng từ đầu tiên của dòng


def _page_lines(page, pno):
    out = []
    for b in page.get_text("rawdict", sort=True)["blocks"]:
        if b.get("type") != 0:
            continue
        for l in b["lines"]:
            chars, sizes = [], []
            for s in l["spans"]:
                for ch in s.get("chars", []):
                    chars.append(ch)
                    sizes.append(s["size"])
            while chars and chars[-1]["c"].isspace():
                chars.pop(); sizes.pop()
            i = 0
            while i < len(chars) and chars[i]["c"].isspace():
                i += 1
            chars, sizes = chars[i:], sizes[i:]
            if not chars:
                continue
            j = 0
            while j < len(chars) and not chars[j]["c"].isspace():
                j += 1
            out.append(Ln(
                page=pno,
                x0=chars[0]["bbox"][0],
                x1=chars[-1]["bbox"][2],
                base=l["spans"][0]["origin"][1],
                size=max(sizes),
                text="".join(c["c"] for c in chars),
                fw=chars[j - 1]["bbox"][2] - chars[0]["bbox"][0],
            ))
    return out


def load_lines(pdf_path):
    doc = fitz.open(pdf_path)
    try:
        width = round(doc[0].rect.width) if len(doc) else 0
        lines = []
        for pno, page in enumerate(doc):
            lines.extend(_page_lines(page, pno))
        return width, lines
    finally:
        doc.close()


def body_size(lines):
    c = Counter()
    for l in lines:
        c[round(l.size, 1)] += len(l.text)
    return c.most_common(1)[0][0] if c else 0


def _pct(vals, q):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(q * len(vals)))] if vals else 0


def estimate_right_edges(pdf_paths):
    """Lề phải của khổ chữ cho từng khổ giấy (khoá = chiều rộng trang làm tròn).

    Mỗi chương cho ra một ứng viên = x1 lớn nhất của các dòng thân bài. Chương nào có đoạn
    dài thì có dòng sát lề nên ứng viên nằm sát lề thật; các chương cùng bố cục sẽ cho ứng viên
    chụm trong ~1pt. Chọn ứng viên LỚN NHẤT mà có >= 2 chương cùng đạt (trong 1pt), nhờ đó
    một chương dị thường (chuỗi dài không ngắt, ảnh, bảng...) tràn lề không kéo lệch cả bộ.
    Ước thấp lề gây nối nhầm đoạn, ước cao chỉ làm bỏ sót nối -> chọn phía an toàn.
    """
    cand = {}
    for p in pdf_paths:
        width, lines = load_lines(p)
        bs = body_size(lines)
        xs = [l.x1 for l in lines if abs(l.size - bs) < 0.6]
        if xs:
            cand.setdefault(width, []).append(max(xs))
    edges = {}
    for width, ms in cand.items():
        ms = sorted(ms, reverse=True)
        pick = ms[0]
        if len(ms) >= 3:
            for m in ms:
                if sum(1 for x in ms if m - 1.0 <= x <= m) >= 2:
                    pick = m
                    break
        edges[width] = pick
    return edges


def line_pitch(lines, bs):
    """Khoảng cách dòng thường P và tài liệu có khoảng cách đoạn (paragraph spacing) hay không.

    P = giá trị khoảng cách NHỎ NHẤT xuất hiện đủ thường xuyên (cụm nhỏ nhất, >= 3 lần);
    cách này không bị kéo lệch khi đa số đoạn chỉ có 1 dòng (khi đó đa số khoảng cách
    giữa 2 dòng là khoảng cách ĐOẠN, không phải khoảng cách dòng).
    has_spacing = có cụm khoảng cách lớn hơn P rõ rệt (>= GAP_RATIO * P).
    """
    deltas = [b.base - a.base for a, b in zip(lines, lines[1:])
              if a.page == b.page and abs(a.size - b.size) < 0.5 and b.base - a.base > 0.6 * bs]
    if not deltas:
        return 0, False
    need = max(3, int(0.02 * len(deltas)))
    P = None
    for d in sorted(deltas):
        if sum(1 for x in deltas if abs(x - d) <= 0.6) >= need:
            P = d
            break
    if P is None:
        return 0, False
    big = sum(1 for x in deltas if GAP_RATIO * P < x < 5 * P)
    return P, big >= max(3, int(0.03 * len(deltas)))


def decide(a, b, ctx, tiebreak=TIEBREAK):
    """Trả về lý do xuống dòng THẬT giữa 2 dòng liên tiếp, hoặc None nếu là ngắt dòng do hết khổ."""
    bs, R, P, has_spacing = ctx["bs"], ctx["R"], ctx["P"], ctx["has_spacing"]
    same_page = a.page == b.page
    if a.size > bs * HEADING_RATIO or b.size > bs * HEADING_RATIO:
        return "heading"
    if same_page and P and (b.base - a.base) > GAP_RATIO * P:
        return "gap"
    if b.x0 > a.x0 + INDENT_EM * b.size:
        return "indent"
    if a.x1 + SPACE_EM * a.size + b.fw <= R + FIT_TOL_PT:
        return "short"            # từ đầu của b còn vừa chỗ => xuống dòng thật
    # Vùng mơ hồ: dòng a sát lề phải nên ngắt dòng do hết khổ HOẶC do hết đoạn đều cho cùng hình dạng.
    # Nếu tài liệu có khoảng cách đoạn và 2 dòng nằm cùng trang, việc KHÔNG có khoảng cách thừa
    # là bằng chứng chắc chắn "cùng đoạn" -> không dùng luật đoán theo văn bản.
    if tiebreak and not (has_spacing and same_page):
        if END_RE.search(a.text) and OPEN_RE.search(b.text):
            return "tiebreak"
        if COLON_RE.search(a.text) and re.match(r"^[\"“‘«「『]", b.text):
            return "tiebreak"
    return None


def make_ctx(lines, right_edge=None):
    bs = body_size(lines)
    R = right_edge if right_edge else max(l.x1 for l in lines if abs(l.size - bs) < 0.6)
    P, has_spacing = line_pitch(lines, bs)
    return {"bs": bs, "R": R, "P": P, "has_spacing": has_spacing}


def build_paragraphs(lines, right_edge=None, tiebreak=TIEBREAK, stats=None):
    if not lines:
        return []
    ctx = make_ctx(lines, right_edge)
    st = stats if stats is not None else Counter()
    if not ctx["has_spacing"]:
        st["mode:no_spacing"] += 1   # PDF không có khoảng cách đoạn -> phải dựa nhiều hơn vào luật đoán
    paras, cur = [], lines[0].text
    for a, b in zip(lines, lines[1:]):
        reason = decide(a, b, ctx, tiebreak)
        if reason:
            st["hard:" + reason] += 1
            paras.append(cur)
            cur = b.text
        else:
            st["soft"] += 1
            # ngắt sau gạch nối/gạch ngang dính liền từ (Ino–Shika–Cho) => nối KHÔNG cách
            if re.search(r"[^\s][-–—]$", a.text) and re.match(r"^\w", b.text):
                cur += b.text
            else:
                cur += " " + b.text
    paras.append(cur)
    return paras



def _sample_evenly(items: list, k: int) -> list:
    if k <= 0 or len(items) <= k:
        return list(items)
    step = len(items) / k
    return [items[int(i * step)] for i in range(k)]


def extract_text(pdf_path: str, right_edges=None, stats=None) -> str:
    if not JOIN_SOFT_WRAPS:
        return _extract_text_plain(pdf_path)
    width, lines = load_lines(pdf_path)
    if not lines:                       # PDF scan / không có lớp chữ -> cách cũ (sẽ bị báo EMPTY như trước)
        return _extract_text_plain(pdf_path)
    R = RIGHT_EDGE_OVERRIDE or (right_edges or {}).get(width)
    return PARAGRAPH_SEP.join(build_paragraphs(lines, R, JOIN_TIEBREAK, stats))


def save_text(txt_path: str, content: str):
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(content)


def count_words(text: str) -> int:
    return len(text.split())


def extract_chapter_number(filename: str):
    """Trích số chương từ tên file, vd 'Chuong_7.pdf' -> 7. None nếu không tìm thấy số nào."""
    m = re.search(r'(\d+)', filename)
    return int(m.group(1)) if m else None

# =============================================================================
# TERMINAL REPORT
# =============================================================================

def _print_report(results: list[dict], avg_words: float):
    """In báo cáo sau khi chạy xong — chỉ in file đáng chú ý."""

    SHORT   = [r for r in results if r.get("flag") == "SHORT"]
    LOW_ANO = [r for r in results if r.get("flag") == "LOW_ANOMALY"]
    HIGH_ANO= [r for r in results if r.get("flag") == "HIGH_ANOMALY"]

    print()
    print("=" * 60)
    print("📊 BÁO CÁO SAU KHI CHẠY")
    print("=" * 60)
    print(f"   Trung bình số từ / file: {avg_words:,.0f} từ")
    print(f"   Ngưỡng nghi vấn ngắn   : < {MIN_WORD_COUNT:,} từ")
    print(f"   Ngưỡng bất thường      : sai số > {int(ANOMALY_THRESHOLD*100)}% so với trung bình")
    print()

    if SHORT:
        print(f"⚠️  NGHI NGỜ FILE NGẮN ({len(SHORT)} file):")
        for r in SHORT:
            print(f"   📁 {r['file']:<45} {r['words']:>6,} từ")
        print()

    if LOW_ANO:
        print(f"📉 NGHI NGỜ FILE NGẮN BẤT THƯỜNG ({len(LOW_ANO)} file):")
        for r in LOW_ANO:
            diff_pct = (avg_words - r['words']) / avg_words * 100
            print(f"   📁 {r['file']:<45} {r['words']:>6,} từ  (thấp hơn TB {diff_pct:.1f}%)")
        print()

    if HIGH_ANO:
        print(f"📈 NGHI NGỜ FILE DÀI BẤT THƯỜNG ({len(HIGH_ANO)} file):")
        for r in HIGH_ANO:
            diff_pct = (r['words'] - avg_words) / avg_words * 100
            print(f"   📁 {r['file']:<45} {r['words']:>6,} từ  (cao hơn TB {diff_pct:.1f}%)")
        print()

    if not SHORT and not LOW_ANO and not HIGH_ANO:
        print("✅ Không có file nghi vấn.")
        print()

# =============================================================================
# MAIN PIPELINE
# =============================================================================

def run():
    _bootstrap()
    logger = _setup_logger()

    session_start = datetime.now()
    logger.info("=" * 60)
    logger.info("SESSION START  %s", session_start.strftime("%Y-%m-%d %H:%M:%S"))
    logger.info("=" * 60)

    all_pdf_files = [f for f in os.listdir(INPUT_DIR) if f.lower().endswith(".pdf")]

    # --- Trích số chương từ tên file; bỏ qua file không xác định được số ---
    numbered_files = []  # list of (chapter_num, filename)
    for f in all_pdf_files:
        num = extract_chapter_number(f)
        if num is None:
            logger.warning("SKIP_NO_NUMBER  %s — không tìm thấy số chương trong tên file", f)
            continue
        numbered_files.append((num, f))

    numbered_files.sort(key=lambda x: x[0])  # sắp đúng thứ tự chương, không theo alphabet
    total = len(numbered_files)

    if total == 0:
        logger.warning("Không tìm thấy file PDF hợp lệ trong '%s'.", INPUT_DIR)
        print("⚠  Không có file PDF nào.")
        return

    # --- Ước lượng lề phải của khổ chữ từ một mẫu các chương (cùng bố cục) ---
    right_edges: dict = {}
    if JOIN_SOFT_WRAPS and not RIGHT_EDGE_OVERRIDE:
        try:
            sample = _sample_evenly([os.path.join(INPUT_DIR, f) for _, f in numbered_files], EDGE_SAMPLE_SIZE)
            right_edges = estimate_right_edges(sample)
            logger.info("RIGHT_EDGES  %s  (mẫu %d chương)",
                        {k: round(v, 1) for k, v in right_edges.items()}, len(sample))
        except Exception as exc:
            logger.warning("RIGHT_EDGES  không ước lượng được (%s) — mỗi file tự ước lượng riêng", exc)

    # --- Tự tính số chữ số cần đệm theo số chương LỚN NHẤT đang có trong Raw ---
    max_chapter = numbered_files[-1][0]
    width = len(str(max_chapter))

    # --- Cảnh báo nếu Translate/ đang có sẵn file đệm số KHÁC độ dài hiện tại —
    # thường do lần chạy trước Raw/ chưa tải đủ chương nên width lúc đó nhỏ hơn ---
    existing_txt = [f for f in os.listdir(OUTPUT_DIR) if f.lower().endswith(".txt")]
    mismatched = []
    for f in existing_txt:
        m = re.search(r'_(\d+)\.txt$', f)
        if m and len(m.group(1)) != width:
            mismatched.append(f)
    if mismatched:
        logger.warning("PADDING_MISMATCH  %d file trong Translate/ đệm số khác %d chữ số hiện "
                        "tại (vd: %s) — có thể do lần trước Raw/ chưa tải đủ chương.",
                        len(mismatched), width, mismatched[0])
        print(f"⚠️  {len(mismatched)} file trong Translate/ đang đệm số khác {width} chữ số "
              f"(vd: {mismatched[0]}) — có thể do lần trước Raw/ chưa tải đủ chương.\n"
              f"   Khuyên nên xoá thư mục Translate/ rồi chạy lại sau khi Raw/ đã đủ hết chương.\n")

    done = skipped = errors = 0
    results: list[dict] = []   # lưu để tính anomaly sau
    session_join = Counter()   # thống kê nối dòng cả phiên

    for idx, (chapter_num, file) in enumerate(numbered_files, 1):
        pdf_path = os.path.join(INPUT_DIR, file)
        txt_name = f"Chương_{chapter_num:0{width}d}.txt"
        txt_path = os.path.join(OUTPUT_DIR, txt_name)

        # --- Terminal: progress ---
        pct = int(idx / total * 100)
        print(f"\r⏳ {idx}/{total} ({pct}%)  {file[:50]:<50}", end="", flush=True)

        # --- Skip đã xử lý ---
        if os.path.exists(txt_path) and not OVERWRITE:
            logger.info("SKIP     %s (đã tồn tại: %s)", file, txt_name)
            skipped += 1
            continue

        t0 = datetime.now()
        try:
            join_stats = Counter()
            raw = extract_text(pdf_path, right_edges, join_stats)

            if not raw.strip():
                logger.warning("EMPTY    %s — không có text", file)
                errors += 1
                continue

            words = count_words(raw)
            save_text(txt_path, raw)

            elapsed = (datetime.now() - t0).total_seconds()
            session_join.update(join_stats)
            hard = sum(v for k, v in join_stats.items() if k.startswith("hard:"))
            logger.info("OK       %s -> %s — %d từ  |  %.2fs  |  %d đoạn, nối %d dòng bị ngắt do hết khổ%s",
                        file, txt_name, words, elapsed, hard + 1 if (hard or join_stats["soft"]) else 0,
                        join_stats["soft"], "  [không có khoảng cách đoạn]" if join_stats["mode:no_spacing"] else "")
            done += 1

            results.append({"file": txt_name, "words": words, "flag": None})

        except Exception as exc:
            logger.error("ERROR    %s — %s", file, exc)
            errors += 1

    # --- Xóa dòng progress, in summary ---
    summary = f"✅ Xong: {done}/{total}  |  ⏩ Bỏ qua: {skipped}  |  ❌ Lỗi: {errors}"
    print(f"\r{summary:<80}")

    # =========================================================================
    # Tính trung bình & đánh dấu anomaly
    # =========================================================================
    processed = [r for r in results]   # chỉ file mới xử lý kỳ này

    if processed:
        avg_words = sum(r["words"] for r in processed) / len(processed)

        for r in processed:
            w = r["words"]
            if w < MIN_WORD_COUNT:
                r["flag"] = "SHORT"
                logger.warning("SUSPECTED_SHORT      %s — %d từ (< %d)",
                               r["file"], w, MIN_WORD_COUNT)
            elif w < avg_words * (1 - ANOMALY_THRESHOLD):
                r["flag"] = "LOW_ANOMALY"
                logger.warning("SUSPECTED_LOW_ANOMALY  %s — %d từ (TB %.0f)",
                               r["file"], w, avg_words)
            elif w > avg_words * (1 + ANOMALY_THRESHOLD):
                r["flag"] = "HIGH_ANOMALY"
                logger.warning("SUSPECTED_HIGH_ANOMALY %s — %d từ (TB %.0f)",
                               r["file"], w, avg_words)

        _print_report(processed, avg_words)
    else:
        avg_words = 0
        print("\n(Không có file nào được xử lý mới trong phiên này.)\n")

    # =========================================================================
    # Session end log
    # =========================================================================
    session_end = datetime.now()
    elapsed_total = (session_end - session_start).total_seconds()
    logger.info("-" * 60)
    if session_join:
        logger.info("JOIN     %s", dict(sorted(session_join.items())))
    logger.info("SUMMARY  done=%d  skipped=%d  errors=%d  total=%d  avg_words=%.0f",
                done, skipped, errors, total, avg_words)
    logger.info("SESSION END    %s  (%.1fs)",
                session_end.strftime("%Y-%m-%d %H:%M:%S"), elapsed_total)
    logger.info("=" * 60)

    print("Hoàn thành Step 2!\n")


# =============================================================================
# ENTRY POINT
# =============================================================================

if __name__ == "__main__":
    run()