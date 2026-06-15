# QwenOCR-MCP

基于 DashScope Qwen 模型的 PDF OCR MCP Server。对 PDF 进行 OCR 后，输出全量合并文本，并按目录结构拆分。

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

#### 方案 A：从 GitHub 直接运行（适合网络畅通环境）

```bash
uvx --from git+https://github.com/NatsUIJM/QwenOCR-MCP qwenocr-mcp
```

#### 方案 B：下载到本地后运行（适合国内网络环境）

先将仓库下载到本地，避免每次启动都从 GitHub 拉取：

```bash
git clone https://github.com/NatsUIJM/QwenOCR-MCP.git
cd QwenOCR-MCP
uvx --from . qwenocr-mcp
```

如果已经脱离仓库目录使用，也可以指定本地路径：

```bash
uvx --from /path/to/QwenOCR-MCP qwenocr-mcp
```

### 3. 在 Claude Code / CherryStudio 中配置

在 MCP 客户端中添加如下 stdio server。推荐国内用户使用「本地路径」方案：

#### 方案 A：GitHub 直拉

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

#### 方案 B：本地路径（推荐国内用户）

```json
{
  "mcpServers": {
    "qwenocr": {
      "command": "uvx",
      "args": ["--from", "/path/to/QwenOCR-MCP", "qwenocr-mcp"],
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
