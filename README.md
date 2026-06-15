# QwenOCR-MCP

基于 DashScope Qwen 模型的 PDF OCR MCP Server。对 PDF 进行 OCR 后，输出全量合并文本，并按目录结构拆分。

## 功能

- 将 PDF 逐页转为图片。
- 调用 Qwen 视觉模型进行 OCR。
- 生成 `merge_{pdf_name}.txt`（全量合并）。
- 若 PDF 包含目录，则额外生成 `按目录合并/` 文件夹，按章节输出 `.txt`。
- 自动清理中间产物（图片、单页 txt、日志、CSV）。

## 快速使用

### 1. 设置 API Key

```bash
export DASHSCOPE_API_KEY="sk-..."
```

可选环境变量：

- `DASHSCOPE_BASE_URL`：默认为 `https://dashscope.aliyuncs.com/compatible-mode/v1`
- `OCR_MODEL_NAME`：默认为 `qwen3.6-flash`
- `OCR_MAX_WORKERS`：默认同 API 并发上限，为 `400`

### 2. 使用 uvx 运行

```bash
uvx --from git+https://github.com/NatsUIJM/QwenOCR-MCP qwenocr-mcp
```

### 3. 在 Claude Code / CherryStudio 中配置

在 MCP 客户端中添加如下 stdio server：

```json
{
  "mcpServers": {
    "qwenocr": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/NatsUIJM/QwenOCR-MCP", "qwenocr-mcp"],
      "env": {
        "DASHSCOPE_API_KEY": "sk-..."
      }
    }
  }
}
```

配置完成后，对 Agent 说：

> 帮我 OCR 处理 `/path/to/document.pdf`

Agent 会自动调用 `ocr_pdf` 工具完成处理。

## 本地开发

```bash
git clone https://github.com/NatsUIJM/QwenOCR-MCP.git
cd QwenOCR-MCP
uv sync
uv run qwenocr-mcp
```

## 工具说明

### `ocr_pdf`

对指定 PDF 进行 OCR。

参数：

- `pdf_path`（必填）：PDF 文件路径。
- `merge_by_toc`（可选，默认 `true`）：是否按目录结构拆分。
- `include_next_page_in_section`（可选，默认 `true`）：当前章节是否包含下一章的起始页。

返回：

- `output_dir`：输出目录路径。
- `full_merge_file`：全量合并文件路径。
- `toc_merge_dir`：按目录合并文件夹路径（无目录时为空字符串）。
- `message`：处理结果说明。

## 注意事项

- 输出目录位于 PDF 同目录，命名为 PDF 文件名（不含扩展名）。
- 工具返回的是文件路径，不返回文件内容，避免大文件撑爆上下文。
- 如需批量处理多个 PDF，让 Agent 反复调用 `ocr_pdf` 即可。

## License

MIT
