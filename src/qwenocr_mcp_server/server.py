"""QwenOCR MCP Server.

对 PDF 进行 OCR 处理，输出全量合并文本，并按目录结构拆分。
输出目录与 PDF 位于同一目录，命名为 PDF 文件名（不含扩展名）。
"""

import asyncio
import base64
import csv
import io
import logging
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import fitz  # PyMuPDF
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.session import ServerSession
from openai import OpenAI
from PIL import Image
from tqdm import tqdm

# ================= 配置区域 =================

DASHSCOPE_BASE_URL = os.getenv(
    "DASHSCOPE_BASE_URL",
    "https://dashscope.aliyuncs.com/compatible-mode/v1",
)
DASHSCOPE_API_KEY = os.getenv("DASHSCOPE_API_KEY")
OCR_MODEL_NAME = os.getenv("OCR_MODEL_NAME", "qwen3.6-flash")
MAX_CONCURRENT_WORKERS = int(os.getenv("OCR_MAX_WORKERS", "400"))

PROMPT = r"""
将图像中的文本转换为纯文本。使用 LaTeX 标记公式，并使用 Markdown 表示表格。除此之外，严禁使用任何其他的 LaTeX 或 Markdown 语法。段落之间请使用换行符分隔；不允许出现其他换行。请使用 `$\underline{\quad}$` 而不是 `\_\_\_` 来表示下划线。具体要求：

1. 请忽略页眉页脚；
2. 使用Markdown而不是HTML来表示表格；
3. 当遇到图片时，请使用`![图片描述]()`来描述图片。图片描述要尽可能体现该图片的主要特征，并且路径应留空。

"""

# =============================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

mcp = FastMCP("qwenocr")


def _ensure_client() -> OpenAI:
    """确保已配置 API Key，并返回 OpenAI 客户端。"""
    if not DASHSCOPE_API_KEY:
        raise ToolError("未配置 DASHSCOPE_API_KEY 环境变量")
    return OpenAI(api_key=DASHSCOPE_API_KEY, base_url=DASHSCOPE_BASE_URL)


def encode_image(image_path: Path) -> str:
    """读取图片并编码为 BASE64。"""
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def process_image(client: OpenAI, image_path: Path, txt_dir: Path, max_retries: int = 5) -> bool:
    """对单张图片进行 OCR，结果写入 txt_dir/{stem}.txt。"""
    file_stem = image_path.stem
    output_path = txt_dir / f"{file_stem}.txt"

    retry_count = 0
    while retry_count < max_retries:
        try:
            base64_image = encode_image(image_path)
            completion = client.chat.completions.create(
                model=OCR_MODEL_NAME,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"},
                            },
                            {"type": "text", "text": PROMPT},
                        ],
                    }
                ],
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                max_tokens=2000,
                temperature=0.7,
            )
            result = completion.choices[0].message.content
            output_path.write_text(result, encoding="utf-8")
            return True
        except Exception as e:
            retry_count += 1
            logger.warning(f"处理图像 {file_stem} 时出错 (尝试 {retry_count}/{max_retries}): {e}")
            if retry_count < max_retries:
                wait_time = 2 ** retry_count
                time.sleep(wait_time)
            else:
                logger.error(f"图像 {file_stem} 处理失败，已达到最大重试次数")
                output_path.write_text(f"OCR处理失败: {e}", encoding="utf-8")
                return False


def convert_pdf_to_images(pdf_path: Path, output_dir: Path, target_max_dim: int = 1500, zoom: float = 2.0) -> bool:
    """使用 PyMuPDF 将 PDF 转换为图片，支持断点续传。"""
    try:
        doc = fitz.open(pdf_path)
        total_pages = len(doc)
        logger.info(f"PDF [{pdf_path.name}] 共有 {total_pages} 页，开始转换...")

        success_count = 0
        skip_count = 0

        for page_num in tqdm(range(total_pages), desc="PDF转图像进度"):
            jpg_filename = f"{pdf_path.stem}_{page_num + 1:04d}.jpg"
            jpg_path = output_dir / jpg_filename

            if jpg_path.exists():
                skip_count += 1
                continue

            page = doc.load_page(page_num)
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat)

            img_data = pix.tobytes("png")
            img = Image.open(io.BytesIO(img_data))

            orig_width, orig_height = img.size
            if orig_width > target_max_dim or orig_height > target_max_dim:
                if orig_width >= orig_height:
                    new_width = target_max_dim
                    new_height = int(orig_height * (target_max_dim / orig_width))
                else:
                    new_height = target_max_dim
                    new_width = int(orig_width * (target_max_dim / orig_height))
                img = img.resize((new_width, new_height), Image.LANCZOS)

            img.save(jpg_path, "JPEG", quality=95)
            success_count += 1

        doc.close()
        logger.info(f"成功转换 {success_count} 页，跳过 {skip_count} 页（已存在）")
        return True
    except Exception as e:
        logger.error(f"转换 PDF {pdf_path.name} 时发生严重错误: {e}")
        return False


def extract_toc(pdf_path: Path, csv_path: Path) -> list[dict[str, Any]]:
    """提取 PDF 目录，返回目录列表；同时写入 CSV。"""
    toc_data: list[dict[str, Any]] = []
    try:
        doc = fitz.open(pdf_path)
        raw_toc = doc.get_toc(simple=True)
        doc.close()

        if not raw_toc:
            logger.warning(f"PDF {pdf_path} 没有检测到目录结构")
            return []

        for item in raw_toc:
            level, title, page_num = item[0], item[1], item[2]
            toc_data.append({
                "title": str(title).strip(),
                "page": page_num,
                "level": level,
            })

        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["title", "page", "level"])
            writer.writeheader()
            writer.writerows(toc_data)

        logger.info(f"目录已提取到 {csv_path}, 共 {len(toc_data)} 项")
        return toc_data
    except Exception as e:
        logger.error(f"提取目录失败: {e}")
        return []


def find_parent_directory(toc: list[dict[str, Any]], current_index: int, output_dir: Path) -> Path:
    """找到当前目录条目的父级目录路径。"""
    current_level = toc[current_index]["level"]
    for i in range(current_index - 1, -1, -1):
        if toc[i]["level"] < current_level:
            parent_title = re.sub(r'[<>"/\\|?*]', "_", toc[i]["title"])
            parent_path = find_parent_directory(toc, i, output_dir)
            return parent_path / parent_title
    return output_dir


def combine_txt_files_by_toc(
    toc: list[dict[str, Any]],
    source_dir: Path,
    output_dir: Path,
    include_next_page: bool = True,
) -> None:
    """根据目录合并 TXT 文件。"""
    txt_files_map: dict[int, Path] = {}
    txt_pattern = re.compile(r".*[_-](\d+)\.txt$")

    for txt_file in source_dir.rglob("*.txt"):
        match = txt_pattern.search(txt_file.name)
        if match:
            page_num = int(match.group(1))
            txt_files_map[page_num] = txt_file

    sorted_pages = sorted(txt_files_map.keys())
    if not sorted_pages:
        logger.error(f"在 {source_dir} 中未匹配到任何带页码的 TXT 文件")
        return

    output_dir.mkdir(parents=True, exist_ok=True)

    for i, entry in enumerate(tqdm(toc, desc="按目录合并")):
        title = entry["title"]
        start_page = entry["page"]
        level = entry["level"]

        if i < len(toc) - 1:
            next_start_page = toc[i + 1]["page"]
            end_page = next_start_page if include_next_page else next_start_page - 1
        else:
            end_page = max(sorted_pages)

        should_create_folder = (
            i < len(toc) - 1 and toc[i + 1]["level"] > level
        )
        safe_title = re.sub(r'[<>"/\\|?*]', "_", title)
        if not safe_title:
            safe_title = f"unnamed_section_{i}"

        if should_create_folder:
            folder_path = output_dir / safe_title if level == 1 else find_parent_directory(toc, i, output_dir) / safe_title
            folder_path.mkdir(parents=True, exist_ok=True)
        else:
            file_dir = output_dir if level == 1 else find_parent_directory(toc, i, output_dir)
            file_dir.mkdir(parents=True, exist_ok=True)
            output_path = file_dir / f"{safe_title}.txt"

            combined_content = ""
            file_count = 0
            for p in sorted_pages:
                if start_page <= p <= end_page:
                    try:
                        content = txt_files_map[p].read_text(encoding="utf-8").strip()
                        if content:
                            combined_content += content + "\n\n"
                            file_count += 1
                    except Exception as e:
                        logger.warning(f"读取文件 {txt_files_map[p]} 时出错: {e}")

            output_path.write_text(combined_content, encoding="utf-8")
            if file_count > 0:
                logger.info(f"创建 {output_path} (包含 {file_count} 个文件, 页码 {start_page}-{end_page})")
            else:
                logger.warning(f"{output_path} 为空，未找到对应页码的 OCR 结果")


def merge_all_txt_files(source_dir: Path, output_path: Path) -> None:
    """按页码顺序合并所有 TXT 文件。"""
    txt_files_map: dict[int, Path] = {}
    txt_pattern = re.compile(r".*[_-](\d+)\.txt$")

    for txt_file in source_dir.rglob("*.txt"):
        match = txt_pattern.search(txt_file.name)
        if match:
            page_num = int(match.group(1))
            txt_files_map[page_num] = txt_file

    sorted_pages = sorted(txt_files_map.keys())
    if not sorted_pages:
        logger.warning(f"在 {source_dir} 中未找到可合并的 TXT 文件")
        return

    combined_content = ""
    file_count = 0
    for page_num in sorted_pages:
        try:
            content = txt_files_map[page_num].read_text(encoding="utf-8").strip()
            if content:
                combined_content += f"===== 第 {page_num} 页 =====\n\n{content}\n\n"
                file_count += 1
        except Exception as e:
            logger.warning(f"读取文件 {txt_files_map[page_num]} 时出错: {e}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(combined_content, encoding="utf-8")
    logger.info(f"全量合并文件已创建: {output_path} (包含 {file_count} 页)")


def _run_ocr_pipeline(
    pdf_path: Path,
    merge_by_toc: bool,
    include_next_page_in_section: bool,
) -> dict[str, str]:
    """同步执行完整 OCR 流水线。"""
    client = _ensure_client()

    output_dir = pdf_path.parent / pdf_path.stem
    ocr_pdf_dir = output_dir / "ocr_pdf"
    txt_dir = output_dir / "ocr_result"
    csv_path = output_dir / f"{pdf_path.stem}_toc.csv"
    full_merge_path = output_dir / f"merge_{pdf_path.stem}.txt"

    output_dir.mkdir(parents=True, exist_ok=True)
    ocr_pdf_dir.mkdir(parents=True, exist_ok=True)
    txt_dir.mkdir(parents=True, exist_ok=True)

    # 1. PDF 转图片
    logger.info("开始将 PDF 转换为图像...")
    if not convert_pdf_to_images(pdf_path, ocr_pdf_dir):
        raise ToolError("PDF 转换为图像失败")

    image_extensions = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".tif", ".gif"}
    image_files = [f for f in ocr_pdf_dir.iterdir() if f.suffix.lower() in image_extensions]
    image_files.sort(key=lambda x: x.name)

    if not image_files:
        raise ToolError(f"在 '{ocr_pdf_dir}' 中未找到图片文件")

    logger.info(f"发现 {len(image_files)} 个图片文件")

    # 2. OCR 处理
    args_list = [
        (client, img_file, txt_dir)
        for img_file in image_files
        if not (txt_dir / f"{img_file.stem}.txt").exists()
    ]
    skipped_count = len(image_files) - len(args_list)
    if skipped_count > 0:
        logger.info(f"跳过 {skipped_count} 个已处理文件，剩余 {len(args_list)} 个待处理")

    if args_list:
        logger.info(f"开始 OCR，最大并发数: {MAX_CONCURRENT_WORKERS}")
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_WORKERS) as executor:
            list(
                tqdm(
                    executor.map(lambda args: process_image(*args), args_list),
                    total=len(args_list),
                    desc="OCR处理进度",
                )
            )

    # 3. 全量合并
    merge_all_txt_files(txt_dir, full_merge_path)

    # 4. 按目录合并
    toc_merge_dir: Path | None = None
    if merge_by_toc:
        toc = extract_toc(pdf_path, csv_path)
        if toc:
            toc_merge_dir = output_dir / "按目录合并"
            combine_txt_files_by_toc(toc, txt_dir, toc_merge_dir, include_next_page_in_section)

    # 5. 清理中间文件
    for item in (ocr_pdf_dir, txt_dir, csv_path):
        try:
            if item.exists():
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
                logger.info(f"已清理中间文件: {item}")
        except Exception as e:
            logger.warning(f"清理 {item} 时出错: {e}")

    return {
        "output_dir": str(output_dir),
        "full_merge_file": str(full_merge_path),
        "toc_merge_dir": str(toc_merge_dir) if toc_merge_dir else "",
        "message": "OCR 处理完成",
    }


@mcp.tool()
async def ocr_pdf(
    pdf_path: str,
    merge_by_toc: bool = True,
    include_next_page_in_section: bool = True,
    ctx: Context[ServerSession, None] | None = None,
) -> dict[str, str]:
    """对指定 PDF 进行 OCR。

    输出目录位于 PDF 同目录下，文件夹名为 PDF 文件名（不含扩展名）。
    始终生成 merge_{pdf_name}.txt；若 PDF 存在目录且 merge_by_toc 为 True，
    则额外生成 按目录合并/ 文件夹。

    Args:
        pdf_path: 待处理的 PDF 文件绝对路径或相对路径。
        merge_by_toc: 是否按目录结构拆分输出，默认为 True。
        include_next_page_in_section: 当前章节是否包含下一章起始页，默认为 True。

    Returns:
        包含 output_dir、full_merge_file、toc_merge_dir、message 的字典。
    """
    pdf_path_obj = Path(pdf_path).expanduser().resolve()
    if not pdf_path_obj.exists():
        raise ToolError(f"PDF 文件不存在: {pdf_path}")
    if pdf_path_obj.suffix.lower() != ".pdf":
        raise ToolError(f"不是 PDF 文件: {pdf_path}")

    if ctx:
        await ctx.info(f"开始处理: {pdf_path_obj}")

    result = await asyncio.to_thread(
        _run_ocr_pipeline,
        pdf_path_obj,
        merge_by_toc,
        include_next_page_in_section,
    )

    if ctx:
        await ctx.info(f"处理完成: {result['output_dir']}")

    return result


def main() -> None:
    """运行 MCP Server。"""
    mcp.run()


if __name__ == "__main__":
    main()
