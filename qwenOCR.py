import os
import base64
import time
from pathlib import Path
import io
from PIL import Image
from openai import OpenAI
import concurrent.futures
import sys
import csv
import logging
import fitz  # PyMuPDF
from tqdm import tqdm
import shutil
import re

# ================= 全局配置区域 =================

# API 配置



DASHSCOPE_BASE_URL = "http://127.0.0.1:8001/v1"
DASHSCOPE_API_KEY = ""
OCR_MODEL_NAME = "Qwen/Qwen3.5-4B"


DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DASHSCOPE_API_KEY = os.getenv('DASHSCOPE_API_KEY')
OCR_MODEL_NAME = "qwen3.6-flash"


# 并发控制：最大同时进行的 OCR 请求数
# 请根据本地 GPU/CPU 负载或 API 限流情况调整此值
MAX_CONCURRENT_WORKERS = 400

# 日志配置
ENABLE_LOGGING = True

# 目录合并控制：是否将下一页包含在当前章节中
# True: 标题A (第1页) - 标题B (第5页) -> 标题A.md 包含第1-5页
# False: 标题A (第1页) - 标题B (第5页) -> 标题A.md 包含第1-4页
INCLUDE_NEXT_PAGE_IN_CURRENT_SECTION = True

PROMPT = r"""
将图像中的文本转换为纯文本。使用 LaTeX 标记公式，并使用 Markdown 表示表格。除此之外，严禁使用任何其他的 LaTeX 或 Markdown 语法。段落之间请使用换行符分隔；不允许出现其他换行。请使用 `$\underline{\quad}$` 而不是 `\_\_\_` 来表示下划线。具体要求：

1. 请忽略页眉页脚；
2. 使用Markdown而不是HTML来表示表格；
3. 当遇到图片时，请使用`![图片描述]()`来描述图片。图片描述要尽可能体现该图片的主要特征，并且路径应留空。

"""
# =============================================

def setup_logging(log_file_path):
    """设置日志配置"""
    if not ENABLE_LOGGING:
        logging.disable(logging.CRITICAL)
        return
        
    # 确保日志目录存在
    log_file_path.parent.mkdir(parents=True, exist_ok=True)
        
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(log_file_path, encoding='utf-8'),
            logging.StreamHandler()
        ]
    )


# 读取本地文件，并编码为 BASE64 格式
def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


# 处理单个图像文件：直接进行OCR
def process_image_file(args):
    image_path, file_stem, txt_dir = args

    try:
        process_image(image_path, file_stem, txt_dir)
        return file_stem
    except Exception as e:
        print(f"处理图像 {image_path} 时出错: {e}")
        return None


# OCR处理单个图片
def process_image(image_path, file_stem, txt_dir, max_retries=5):
    retry_count = 0

    # 初始化OpenAI客户端（在循环外复用，避免每次重试都创建新实例）
    client = OpenAI(
        api_key=DASHSCOPE_API_KEY,
        base_url=DASHSCOPE_BASE_URL,
    )

    while retry_count < max_retries:
        try:
            # 编码图片
            base64_image = encode_image(image_path)

            # 发送请求
            completion = client.chat.completions.create(
                model=OCR_MODEL_NAME,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{base64_image}"}
                            },
                            {"type": "text", "text": PROMPT},
                        ],

                    }
                ],
                extra_body={"chat_template_kwargs": {"enable_thinking": False}},
                #extra_body={"enable_thinking": False} ,
                max_tokens=2000,
                temperature=0.7,
            )
            
            # 获取结果
            result = completion.choices[0].message.content
            
            # 保存结果到 ocr_result 直接目录下
            output_path = os.path.join(txt_dir, f"{file_stem}.txt")
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(result)
            
            return True
            
        except Exception as e:
            retry_count += 1
            print(f"处理图像 {file_stem} 时出错 (尝试 {retry_count}/{max_retries}): {e}")
            if retry_count < max_retries:
                # 指数退避策略
                wait_time = 2 ** retry_count
                print(f"等待 {wait_time} 秒后重试...")
                time.sleep(wait_time)
            else:
                print(f"图像 {file_stem} 处理失败，已达到最大重试次数")
                # 保存错误信息
                output_path = os.path.join(txt_dir, f"{file_stem}.txt")
                with open(output_path, "w", encoding="utf-8") as f:
                    f.write(f"OCR处理失败: {e}")
                return False


# 查找根目录下的所有PDF文件
def find_pdf_files(root_dir):
    pdf_files = list(Path(root_dir).rglob("*.pdf"))
    return pdf_files


# 让用户选择一个PDF文件
def select_pdf_file(pdf_files):
    if len(pdf_files) == 0:
        print("未找到任何PDF文件")
        return None
    elif len(pdf_files) == 1:
        return pdf_files[0]
    else:
        print("发现多个PDF文件，请选择一个:")
        for i, pdf in enumerate(pdf_files):
            print(f"[{i+1}] {pdf}")
        while True:
            try:
                choice = int(input("请输入数字选择: ")) - 1
                if 0 <= choice < len(pdf_files):
                    return pdf_files[choice]
                else:
                    print("无效的选择，请重新输入")
            except ValueError:
                print("请输入有效数字")


def convert_pdf_to_images_pymupdf(pdf_path, output_dir, target_max_dim=1500, zoom=2.0):
    """
    使用 PyMuPDF 将 PDF 转换为图片。
    支持断点续传：如果图片已存在，则跳过。
    """
    try:
        doc = fitz.open(pdf_path)
        total_pages = len(doc)
        print(f"PDF [{pdf_path.name}] 共有 {total_pages} 页，开始转换...")
        
        success_count = 0
        skip_count = 0
        
        for page_num in tqdm(range(total_pages), desc="PDF转图像进度"):
            # 文件名格式: {pdf_stem}_{page_num:04d}.jpg
            jpg_filename = f"{pdf_path.stem}_{page_num + 1:04d}.jpg"
            jpg_path = output_dir / jpg_filename
            
            # 断点续传逻辑：检查文件是否已存在
            if jpg_path.exists():
                skip_count += 1
                continue
            
            page = doc.load_page(page_num)
            
            # 1. 渲染页面为 Pixmap
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat)
            
            # 2. 转换为 PIL Image
            img_data = pix.tobytes("png")
            img = Image.open(io.BytesIO(img_data))
            
            # 3. 调整大小
            orig_width, orig_height = img.size
            if orig_width > target_max_dim or orig_height > target_max_dim:
                if orig_width >= orig_height:
                    new_width = target_max_dim
                    new_height = int(orig_height * (target_max_dim / orig_width))
                else:
                    new_height = target_max_dim
                    new_width = int(orig_width * (target_max_dim / orig_height))
                img = img.resize((new_width, new_height), Image.LANCZOS)
            
            # 4. 保存为 JPG
            img.save(jpg_path, 'JPEG', quality=95)
            success_count += 1
            
        doc.close()
        print(f"成功转换 {success_count} 页，跳过 {skip_count} 页（已存在）。")
        return True
        
    except Exception as e:
        print(f"转换 PDF {pdf_path.name} 时发生严重错误: {e}")
        return False


def extract_toc_to_csv(pdf_path, csv_path):
    """提取PDF目录到CSV文件 (使用 PyMuPDF)"""
    logger = logging.getLogger(__name__)
    toc_data = []
    
    try:
        doc = fitz.open(pdf_path)
        raw_toc = doc.get_toc(simple=True)
        doc.close()
        
        if not raw_toc:
            logger.warning(f"PDF {pdf_path} 没有检测到目录结构")
            return []

        for item in raw_toc:
            level, title, page_num = item[0], item[1], item[2]
            clean_title = str(title).strip()
            adjusted_page = page_num
            
            toc_data.append({
                'title': clean_title,
                'page': adjusted_page,
                'level': level
            })
        
        # 写入CSV
        with open(csv_path, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=['title', 'page', 'level'])
            writer.writeheader()
            writer.writerows(toc_data)
            
        logger.info(f"目录已提取到 {csv_path}, 共 {len(toc_data)} 项")
        return toc_data
        
    except Exception as e:
        logger.error(f"提取目录失败: {e}")
        return []


def find_parent_directory(toc, current_index, output_dir):
    """找到当前条目的父级目录路径"""
    current_level = toc[current_index]['level']
    
    for i in range(current_index - 1, -1, -1):
        if toc[i]['level'] < current_level:
            parent_title = toc[i]['title'].replace('/', '_').replace('\\', '_').replace(':', '_').replace('*', '_').replace('?', '_').replace('"', '_').replace('<', '_').replace('>', '_').replace('|', '_')
            parent_path = find_parent_directory(toc, i, output_dir)
            return os.path.join(parent_path, parent_title)
    
    return output_dir


def combine_txt_files_by_toc(toc, source_dir, output_dir):
    """根据目录合并TXT文件（OCR结果），基于真实页码分配。"""
    logger = logging.getLogger(__name__)

    txt_files_map = {}
    txt_pattern = re.compile(r'.*[_-](\d+)\.txt$')
    
    for txt_file in Path(source_dir).rglob("*.txt"):
        match = txt_pattern.search(txt_file.name)
        if match:
            page_num = int(match.group(1))
            txt_files_map[page_num] = txt_file

    sorted_pages = sorted(txt_files_map.keys())
    
    if not sorted_pages:
        logger.error(f"[OCR模式] 严重错误：在 {source_dir} 中未匹配到任何带有页码的 TXT 文件！请检查文件命名格式。")
        return

    os.makedirs(output_dir, exist_ok=True)
    logger.info(f"[OCR模式] 创建主目录: {output_dir}")

    for i, entry in enumerate(tqdm(toc, desc="[OCR模式] 处理目录条目")):
        title = entry['title']
        start_page = entry['page']
        level = entry['level']

        if i < len(toc) - 1:
            next_start_page = toc[i + 1]['page']
            if INCLUDE_NEXT_PAGE_IN_CURRENT_SECTION:
                end_page = next_start_page
            else:
                end_page = next_start_page - 1
        else:
            end_page = max(sorted_pages) if sorted_pages else start_page

        should_create_folder = False
        if i < len(toc) - 1 and toc[i + 1]['level'] > entry['level']:
            should_create_folder = True

        safe_title = re.sub(r'[<>:"/\\|?*]', '_', title)
        if not safe_title:
            safe_title = f"unnamed_section_{i}"

        logger.debug(f"[OCR模式] 处理条目: {title} (level {level}), 页面范围: {start_page}-{end_page}, 创建文件夹: {should_create_folder}")

        if should_create_folder:
            if level == 1:
                folder_path = os.path.join(output_dir, safe_title)
            else:
                parent_dir = find_parent_directory(toc, i, output_dir)
                folder_path = os.path.join(parent_dir, safe_title)

            os.makedirs(folder_path, exist_ok=True)
            logger.info(f"[OCR模式] 创建文件夹: {folder_path} (level {level})")
        else:
            if level == 1:
                file_dir = output_dir
            else:
                file_dir = find_parent_directory(toc, i, output_dir)

            os.makedirs(file_dir, exist_ok=True)
            output_path = os.path.join(file_dir, f"{safe_title}.md")

            files_in_range = []
            for p in sorted_pages:
                if start_page <= p <= end_page:
                    files_in_range.append(txt_files_map[p])

            combined_content = ""
            file_count = 0
            for txt_path in files_in_range:
                try:
                    with open(txt_path, 'r', encoding='utf-8') as f:
                        content = f.read().strip()
                        if content:
                            combined_content += content + "\n\n"
                            file_count += 1
                except Exception as e:
                    logger.warning(f"[OCR模式] 读取文件 {txt_path} 时出错: {e}")

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(combined_content)

            if file_count > 0:
                logger.info(f"[OCR模式] 创建MD文件: {output_path} (包含 {file_count} 个TXT文件, 页码范围 {start_page}-{end_page})")
            else:
                logger.warning(f"[OCR模式] MD文件 {output_path} 为空，未找到对应页码的OCR结果")

    logger.info("[OCR模式] 所有TXT文件均已按页码正确分配并合并完成")


def merge_all_txt_files(source_dir, output_path):
    """按页码顺序将所有 TXT 文件合并为一个完整文件。"""
    logger = logging.getLogger(__name__)

    txt_files_map = {}
    txt_pattern = re.compile(r'.*[_-](\d+)\.txt$')

    for txt_file in Path(source_dir).rglob("*.txt"):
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
        txt_path = txt_files_map[page_num]
        try:
            with open(txt_path, 'r', encoding='utf-8') as f:
                content = f.read().strip()
                if content:
                    combined_content += f"===== 第 {page_num} 页 =====\n\n{content}\n\n"
                    file_count += 1
        except Exception as e:
            logger.warning(f"读取文件 {txt_path} 时出错: {e}")

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(combined_content)

    logger.info(f"全量合并文件已创建: {output_path} (包含 {file_count} 页)")


# 主函数
def main():
    # 查找并让用户选择PDF文件
    root_dir = "."
    pdf_files = find_pdf_files(root_dir)
    selected_pdf = select_pdf_file(pdf_files)
    
    if not selected_pdf:
        print("没有选中任何PDF文件")
        sys.exit(1)
    
    # 构建与PDF同名的输出目录
    pdf_name = selected_pdf.stem
    output_dir = selected_pdf.parent / pdf_name
    ocr_pdf_dir = output_dir / "ocr_pdf"
    txt_dir = output_dir / "ocr_result"
    log_file_path = output_dir / 'pdf_processing.log'
    csv_path = output_dir / f'{pdf_name}_toc.csv'

    # 确保输出目录存在
    output_dir.mkdir(parents=True, exist_ok=True)
    ocr_pdf_dir.mkdir(parents=True, exist_ok=True)
    os.makedirs(txt_dir, exist_ok=True)

    # 尽早设置日志
    setup_logging(log_file_path)
    logger = logging.getLogger(__name__)
    
    # 1. 将PDF转换为图像 (使用 PyMuPDF) - 支持断点续传
    print("开始将PDF转换为图像...")
    success = convert_pdf_to_images_pymupdf(selected_pdf, ocr_pdf_dir)
    
    if not success:
        print("PDF转换失败")
        sys.exit(1)
    
    # 2. 查找目录中的所有图片文件
    image_extensions = ('.jpg', '.jpeg', '.png', '.bmp', '.tiff', '.tif', '.gif')
    image_files = [f for f in ocr_pdf_dir.iterdir() if f.suffix.lower() in image_extensions]
    
    # 排序图片文件
    image_files.sort(key=lambda x: x.name)
    
    if not image_files:
        print(f"错误: 在 '{ocr_pdf_dir}' 中未找到图片文件")
        sys.exit(1)
    
    print(f"发现 {len(image_files)} 个图片文件")

    # 准备参数列表，并过滤掉已处理的文件（断点续传核心逻辑）
    args_list = []
    skipped_count = 0
    for img_file in image_files:
        file_stem = img_file.stem
        # 检查对应的txt文件是否已存在
        txt_output_path = Path(txt_dir) / f"{file_stem}.txt"
        if txt_output_path.exists():
            skipped_count += 1
            continue
        # 注意：这里不再传递 rate_limiter
        args_list.append((str(img_file), file_stem, txt_dir))

    if skipped_count > 0:
        print(f"跳过 {skipped_count} 个已处理的文件，剩余 {len(args_list)} 个文件待处理。")
    
    if not args_list:
        print("所有文件已处理完毕，跳过OCR阶段。")
    else:
        print(f"开始处理 {len(args_list)} 个图片文件，最大并发数: {MAX_CONCURRENT_WORKERS}")
        
        # 使用线程池并行处理，直接使用全局变量控制并发
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT_WORKERS) as executor:
            futures = [executor.submit(process_image_file, args) for args in args_list]
            
            # 使用tqdm显示进度
            for future in tqdm(concurrent.futures.as_completed(futures), total=len(futures), desc="OCR处理进度"):
                try:
                    future.result()
                except Exception as e:
                    print(f"任务执行异常: {e}")

    print(f"OCR处理完成，临时结果保存在: {txt_dir}")
    
    # 3. 合并所有 TXT 为一个完整文件
    full_merge_path = output_dir / f"merge_{pdf_name}.txt"
    try:
        merge_all_txt_files(str(txt_dir), str(full_merge_path))
        print(f"全量合并文件已保存: {full_merge_path}")
    except Exception as e:
        logger.error(f"生成全量合并文件时出错: {e}")
        print(f"生成全量合并文件时出错: {e}")
        import traceback
        traceback.print_exc()

    # 4. 按目录结构合并（如果 PDF 存在目录）
    try:
        toc = extract_toc_to_csv(str(selected_pdf), str(csv_path))

        if toc:
            toc_merge_dir = output_dir / "按目录合并"
            combine_txt_files_by_toc(toc, str(txt_dir), str(toc_merge_dir))
            print(f"目录合并完成，输出文件保存在: {toc_merge_dir}")
        else:
            logger.warning("未提取到目录，跳过目录合并步骤。")
            print("未提取到目录，跳过目录合并步骤。")

    except Exception as e:
        logger.error(f"目录合并时出错: {e}")
        print(f"目录合并时出错: {e}")
        import traceback
        traceback.print_exc()

    # 5. 清理中间文件，仅保留最终输出
    # 先关闭日志句柄，避免 Windows 下删除已打开日志文件失败
    logging.shutdown()

    cleanup_items = [ocr_pdf_dir, txt_dir, log_file_path, csv_path]
    for item in cleanup_items:
        try:
            if item.exists():
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
                print(f"已清理中间文件: {item}")
        except Exception as e:
            print(f"清理 {item} 时出错: {e}")

    print(f"全部处理完成，最终输出保存在: {output_dir}")


if __name__ == "__main__":
    main()