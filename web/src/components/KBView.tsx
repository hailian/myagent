import { useCallback, useEffect, useRef, useState } from "react";
import { api, type KBDocument, type KBSearchHit } from "../api";
import { formatLegScores } from "../lib/legScores";

const ACCEPT = ".pdf,.md,.markdown,.txt,.docx,.html,.htm,.csv,.json";

/** 知识库管理：文件/PDF 上传、文本入库、文档管理、检索测试。 */
export function KBView() {
  const [kb, setKb] = useState("support");
  const [documents, setDocuments] = useState<KBDocument[]>([]);
  const [file, setFile] = useState<File | null>(null);
  const [fileTitle, setFileTitle] = useState("");
  const [pasteText, setPasteText] = useState("");
  const [pasteTitle, setPasteTitle] = useState("");
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<KBSearchHit[] | null>(null);
  const [busy, setBusy] = useState("");
  const [uploadPercent, setUploadPercent] = useState(0);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const refresh = useCallback(async () => {
    try {
      const { documents } = await api.kbDocuments();
      setDocuments(documents);
    } catch (err) {
      setMessage({ ok: false, text: String(err) });
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const visible = documents.filter((doc) => doc.kb === kb);

  const uploadFile = async () => {
    if (!file || busy) return;
    setBusy("upload");
    setUploadPercent(0);
    setMessage(null);
    try {
      // XHR 上传：fetch 拿不到上传进度，大 PDF 需要进度条
      const document = await api.kbIngestFileWithProgress(file, kb, fileTitle, setUploadPercent);
      setUploadPercent(100);
      setMessage({ ok: true, text: `已入库「${document.title}」：${document.chunk_count} 个块` });
      setFile(null);
      setFileTitle("");
      if (fileInputRef.current) fileInputRef.current.value = "";
      refresh();
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy("");
    }
  };

  const ingestText = async () => {
    if (!pasteText.trim() || busy) return;
    setBusy("paste");
    setMessage(null);
    try {
      // 空标题交由后端生成唯一标题——固定字面量 + replace_existing 默认 True 会静默替换上一份空标题文档（第五轮中-7）
      const { document } = await api.kbIngestText(pasteText, kb, pasteTitle, 300, 60);
      setMessage({ ok: true, text: `已入库「${document.title}」：${document.chunk_count} 个块` });
      setPasteText("");
      setPasteTitle("");
      refresh();
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy("");
    }
  };

  const search = async () => {
    if (!query.trim() || busy) return;
    setBusy("search");  // 保留操作成功提示，不被检索流程覆盖
    try {
      const { results } = await api.kbSearch(query, null, 5); // 跨全部知识库
      setHits(results);
      refresh(); // API Key 可能在挂载后才填入，此时补拉文档列表
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy("");
    }
  };

  const remove = async (id: string, title: string) => {
    if (!confirm(`删除文档「${title}」及其所有知识块？`)) return;
    try {
      await api.kbDelete(id);
      setMessage({ ok: true, text: `已删除「${title}」` });
      refresh();
    } catch (err) {
      setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) });
    }
  };

  return (
    <div className="panel kb-layout">
      <div className="kb-column">
        <h2>上传文档</h2>
        <div className="kb-field">
          <label>知识库</label>
          <input value={kb} onChange={(event) => setKb(event.target.value.trim())} placeholder="support / products / ..." />
        </div>
        <div className="kb-upload">
          <input
            ref={fileInputRef}
            type="file"
            accept={ACCEPT}
            onChange={(event) => {
              const picked = event.target.files?.[0] ?? null;
              setFile(picked);
              if (picked) setFileTitle(picked.name.replace(/\.[^.]+$/, ""));  // 默认标题=去扩展名文件名
            }}
          />
          <input
            value={fileTitle}
            onChange={(event) => setFileTitle(event.target.value)}
            placeholder="标题（可选，默认取文档首行标题/文件名）"
          />
          <button className="ghost" onClick={uploadFile} disabled={!file || busy === "upload"}>
            {busy === "upload" ? "解析入库中…" : "上传 PDF / 文档"}
          </button>
          {busy === "upload" && (
            <div className="kb-upload-progress">
              <div className="kb-upload-progress-bar" style={{ width: `${uploadPercent}%` }} />
              <span className="kb-upload-progress-text">{uploadPercent}%</span>
            </div>
          )}
          <div className="hint">支持 PDF（含文本层）、Markdown、Word、HTML、TXT、CSV；单文件 ≤ 20MB</div>
        </div>
        <div className="kb-upload">
          <textarea
            value={pasteText}
            onChange={(event) => setPasteText(event.target.value)}
            placeholder="或直接粘贴文本内容入库…"
            rows={5}
          />
          <div className="kb-row">
            <input value={pasteTitle} onChange={(event) => setPasteTitle(event.target.value)} placeholder="标题" />
            <button className="ghost" onClick={ingestText} disabled={!pasteText.trim() || busy === "paste"}>
              {busy === "paste" ? "入库中…" : "文本入库"}
            </button>
          </div>
        </div>

        <h2 style={{ marginTop: 24 }}>检索测试（跨全部知识库）</h2>
        <div className="kb-row">
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              // 输入法组合中的 Enter 不是检索意图（中-14，与 ChatView 同口径）
              if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
              if (event.key === "Enter") search();
            }}
            placeholder="试试换个说法提问，验证语义检索…"
          />
          <button className="ghost" onClick={search} disabled={!query.trim() || busy === "search"}>
            {busy === "search" ? "检索中…" : "检索"}
          </button>
        </div>
        {hits !== null && (
          <div className="kb-hits">
            {hits.length === 0 && <div className="empty">没有命中的知识块</div>}
            {hits.map((hit) => {
              const legScores = formatLegScores(hit);
              return (
                <div key={hit.chunk_id} className="kb-hit">
                  <div className="head">
                    score={hit.score.toFixed(4)}
                    {legScores ? ` · ${legScores}` : ""} · {hit.title}
                    {hit.page ? ` · 第 ${hit.page} 页` : ""} · {hit.kb}
                  </div>
                  <pre>{hit.text.slice(0, 300)}</pre>
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className="kb-column wide">
        <div className="kb-row" style={{ alignItems: "center", justifyContent: "space-between" }}>
          <h2>文档列表{visible.length ? `（${kb}：${visible.length} 篇）` : ""}</h2>
          <button className="ghost" onClick={refresh}>刷新</button>
        </div>
        {message && <div className={`banner ${message.ok ? "banner-ok" : "banner-error"}`}>{message.text}</div>}
        <table className="grid">
          <thead>
            <tr>
              <th>标题</th>
              <th>知识库</th>
              <th>块数</th>
              <th>来源</th>
              <th>入库时间</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {/* 与标题计数同口径：只渲染选中知识库的文档（全库核对七 低项——原渲染全部 KB，
                标题却写（kb：N 篇），表格行数与计数对不上且未选中 KB 时看似全部归属当前 KB） */}
            {visible.map((doc) => (
              <tr key={doc.id}>
                <td>
                  <b>{doc.title}</b>
                </td>
                <td>{doc.kb}</td>
                <td>{doc.chunk_count}</td>
                <td style={{ fontSize: 12, color: "var(--muted)" }}>{doc.source || "-"}</td>
                <td style={{ fontSize: 12, color: "var(--muted)" }}>
                  {new Date(doc.created_at * 1000).toLocaleString()}
                </td>
                <td>
                  <button className="ghost danger" onClick={() => remove(doc.id, doc.title)}>
                    删除
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!documents.length && <div className="empty">还没有文档，先在左侧上传一个 PDF 试试</div>}
      </div>
    </div>
  );
}
