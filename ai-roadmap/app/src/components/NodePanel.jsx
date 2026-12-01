import { useEffect, useRef, useState } from 'react'
import { categoryColor, categoryLabel } from '@/lib/roadmap-layout'
import { BookmarkCheck, BookmarkPlus, BookOpen, Globe, MessageCircle, Send, Sparkles } from 'lucide-react'
import { PinkOwlMascot } from '@shared/mascot'
import EditPanel from './EditPanel'
import { External, Plus } from './icons'

const NODE_ASK_PRESETS = [
  'อธิบายหัวข้อนี้แบบละเอียดและสรุปสาระสำคัญ',
  'ก่อนเรียนหัวข้อนี้ควรมีพื้นฐานอะไรบ้าง',
  'ยกตัวอย่างการใช้งานจริงและแนวคำถามทบทวน',
]

const PLAN_ASK_PRESETS = [
  'สรุปภาพรวมของ Roadmap นี้และจุดสำคัญที่ต้องโฟกัส',
  'ควรแบ่งเวลาอ่านและฝึกปฏิบัติอย่างไรให้ครบแผน',
]

function Sources({ sources }) {
  const library = (sources || []).filter((s) => s.kind === 'library' || s.kind === 'private')
  const web = (sources || []).filter((s) => s.kind === 'web' && s.url)
  if (!library.length && !web.length) return null
  return (
    <>
      {library.length > 0 && (
        <section className="panel-section">
          <h3 className="panel-label">จากคลังความรู้</h3>
          {library.map((source, index) => (
            <div className="source" key={`lib-${index}`}>
              {source.kind === 'private' ? 'ไฟล์ส่วนตัวของผู้สร้าง' : source.title}
              {source.origin && <span className="source-meta">{source.origin}</span>}
            </div>
          ))}
        </section>
      )}
      {web.length > 0 && (
        <section className="panel-section">
          <h3 className="panel-label">จากเว็บ</h3>
          {web.map((source, index) => (
            <a className="source source-link" key={`web-${index}`} href={source.url} target="_blank" rel="noopener noreferrer">
              <span>
                {source.title || source.url}
                <span className="source-meta">{hostOf(source.url)}</span>
              </span>
              <External />
            </a>
          ))}
          <p className="hint">ข้อมูลจากเว็บ ควรตรวจสอบก่อนนำไปใช้</p>
        </section>
      )}
    </>
  )
}

// Every node lists its own pages; the plan-wide list is a summary, so it starts short.
const PLAN_PAGES_PREVIEW = 8

/** What the whole plan was built from, shown before any node is selected. */
function PlanGrounding({ grounding }) {
  const [showAll, setShowAll] = useState(false)
  if (!grounding) return null
  const pages = (grounding.web_sources || []).map((page) => ({ kind: 'web', ...page }))
  const shown = showAll ? pages : pages.slice(0, PLAN_PAGES_PREVIEW)
  return (
    <>
      <section className="panel-section">
        <h3 className="panel-label">แหล่งความรู้ที่ใช้</h3>
        <div className="source">
          <span>
            {grounding.label}
            {grounding.scope_label && <span className="source-meta">{grounding.scope_label}</span>}
          </span>
        </div>
        {grounding.web_mode !== 'off' && grounding.web_available === false && (
          <p className="hint">โมเดลที่ตั้งค่าไว้ค้นเว็บไม่ได้ แผนนี้จึงไม่มีข้อมูลจากเว็บ</p>
        )}
        {grounding.web_empty && <p className="hint">ค้นเว็บแล้ว แต่ไม่พบหน้าที่ใช้อ้างอิงได้</p>}
      </section>
      <Sources sources={shown} />
      {pages.length > PLAN_PAGES_PREVIEW && (
        <button type="button" className="link-button" onClick={() => setShowAll((value) => !value)}>
          {showAll ? 'ย่อรายการ' : `ดูหน้าเว็บทั้งหมด ${pages.length} หน้า`}
        </button>
      )}
    </>
  )
}

function hostOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return ''
  }
}

/** Interactive AI Q&A scoped to the currently clicked node (or whole roadmap). */
function NodeAskTab({ roadmap, node, ask }) {
  const [question, setQuestion] = useState('')
  const [webMode, setWebMode] = useState('auto')
  const endRef = useRef(null)
  const messages = ask?.messages || []

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' })
  }, [messages.length, ask?.busy])

  const send = async (textToSend) => {
    const clean = (textToSend ?? question).trim()
    if (!clean || ask?.busy || ask?.disabledReason) return
    setQuestion('')
    await ask.onAsk(clean, webMode)
  }

  const handleSubmit = (event) => {
    event.preventDefault()
    void send()
  }

  const presets = node ? NODE_ASK_PRESETS : PLAN_ASK_PRESETS

  return (
    <div className="ask-tab">
      <div className="ask-context-banner">
        <span className="panel-label">{node ? 'กำลังถาม AI เกี่ยวกับหัวข้อ' : 'กำลังถาม AI เกี่ยวกับทั้ง Roadmap'}</span>
        <strong className="ask-context-title">{node ? node.label : roadmap?.title}</strong>
        {!node && (
          <span className="hint">คลิกที่กล่องหัวข้อใดก็ได้บนแผนผังด้านซ้าย เพื่อสลับไปถามเจาะจงหัวข้อนั้นทันที</span>
        )}
        {ask?.myUsage && (
          <div className="ask-user-ledger">
            <span>สะสม 30 วัน: {ask.myUsage.questions} คำถาม</span>
            <span>· {Number(ask.myUsage.total_tokens || 0).toLocaleString()} tokens</span>
            {ask.myUsage.cache_hits > 0 && <span>· ประหยัดจากความจำ {ask.myUsage.cache_hits} ครั้ง</span>}
          </div>
        )}
      </div>

      <div className="ask-thread">
        {messages.length === 0 ? (
          <div className="ask-empty">
            <PinkOwlMascot mood="point" size={48} />
            <p className="hint center">
              {node
                ? `เลือกคำถามด่วนหรือพิมพ์ถาม AI เกี่ยวกับ “${node.label}” ได้เลย`
                : 'เลือกคำถามด่วนหรือพิมพ์ถามเกี่ยวกับ Roadmap นี้ได้เลย'}
            </p>
            <div className="ask-presets">
              {presets.map((preset) => (
                <button
                  key={preset}
                  type="button"
                  className="chip chip-button"
                  disabled={ask?.busy || Boolean(ask?.disabledReason)}
                  onClick={() => void send(preset)}
                >
                  {preset}
                </button>
              ))}
            </div>
          </div>
        ) : (
          <>
            {messages.map((msg, idx) => (
              <div key={idx} className={msg.role === 'user' ? 'ask-msg ask-msg-user' : 'ask-msg ask-msg-ai'}>
                <div className="ask-msg-body">{msg.content}</div>
                {msg.role === 'assistant' && msg.cached && (
                  <span className="ask-badge">ตอบจากความจำที่เคยค้นไว้ (ตรวจสอบโดย AI)</span>
                )}
                {msg.role === 'assistant' && (msg.usage || msg.charged != null) && (
                  <div className="ask-cost-meta">
                    <span>{msg.charged ? `หัก ${msg.charged} แต้ม` : '0 แต้ม'}</span>
                    {msg.usage?.total_tokens > 0 && (
                      <span>· {msg.usage.total_tokens.toLocaleString()} tokens</span>
                    )}
                    {msg.usage?.cost_usd > 0 && (
                      <span>
                        · ประมาณ ${msg.usage.cost_usd.toFixed(4)} (~฿{msg.usage.cost_thb.toFixed(2)})
                      </span>
                    )}
                  </div>
                )}
                {msg.role === 'assistant' && typeof ask?.onRemember === 'function' && (
                  <div className="ask-msg-actions">
                    <button
                      type="button"
                      className={`ask-remember-btn ${msg.remembered ? 'ask-remember-saved' : ''}`}
                      disabled={msg.remembered || ask?.rememberingIdx === idx}
                      onClick={() => void ask.onRemember(idx)}
                    >
                      {msg.remembered ? <BookmarkCheck size={14} aria-hidden="true" /> : <BookmarkPlus size={14} aria-hidden="true" />}
                      <span>
                        {msg.remembered
                          ? 'จำเข้าคลังส่วนตัวแล้ว'
                          : ask?.rememberingIdx === idx
                            ? 'กำลังบันทึก…'
                            : 'จำเข้าคลังส่วนตัวไว้ใช้ต่อ'}
                      </span>
                    </button>
                  </div>
                )}
                {msg.role === 'assistant' && (msg.web_sources || []).length > 0 && (
                  <div className="ask-refs">
                    {msg.web_sources.map((src, sIdx) => (
                      <a
                        key={sIdx}
                        className="ask-ref-link"
                        href={src.url}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        <External />
                        <span>{src.title || hostOf(src.url)}</span>
                      </a>
                    ))}
                  </div>
                )}
              </div>
            ))}
            {ask?.busy && (
              <div className="ask-msg ask-msg-ai ask-msg-loading" role="status">
                <PinkOwlMascot mood="map" size={40} label="AI กำลังค้นและตอบ" />
                <span className="hint">AI กำลังอ่านเอกสารและเรียบเรียงคำตอบละเอียด…</span>
              </div>
            )}
            <div ref={endRef} />
          </>
        )}
      </div>

      <form className="ask-form" onSubmit={handleSubmit}>
        <label className="ask-web-toggle">
          <input
            type="checkbox"
            checked={webMode !== 'off'}
            disabled={ask?.busy}
            onChange={(e) => setWebMode(e.target.checked ? 'auto' : 'off')}
          />
          <span>ค้นเว็บเพิ่มเติมอัตโนมัติถ้าคลังไม่มีข้อมูล</span>
        </label>
        <div className="ask-input-row">
          <textarea
            className="ask-textarea"
            rows={2}
            maxLength={2000}
            value={question}
            disabled={ask?.busy}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder={node ? `ถาม AI เรื่อง ${node.label}…` : 'พิมพ์คำถามเกี่ยวกับ Roadmap นี้…'}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                void send()
              }
            }}
          />
          <button
            type="submit"
            className="btn btn-primary ask-send-btn"
            disabled={!question.trim() || ask?.busy || Boolean(ask?.disabledReason)}
            title={ask?.disabledReason || 'ส่งคำถาม'}
            aria-label="ส่งคำถาม"
          >
            <Send size={16} aria-hidden="true" />
          </button>
        </div>
        <p className="hint">
          {ask?.disabledReason ||
            (ask?.exempt
              ? 'ถาม AI แบบละเอียดจากเอกสารในแผน (ฟรี)'
              : `ถาม AI แบบละเอียดจากเอกสารในแผน · ${ask?.cost ?? 1} แต้ม/คำถาม`)}
        </p>
      </form>
    </div>
  )
}

/**
 * Unified right sidebar:
 * - "รายละเอียด": node details, sources, expand (up to 5 levels), find references, quick Ask AI button
 * - "ถาม AI": interactive AI chat scoped to the clicked node (or whole roadmap)
 * - "แก้ด้วย AI": embedded EditPanel moved from top bar into the sidebar
 */
export default function NodePanel({
  roadmap,
  node,
  mainIndex,
  childCount,
  activeTab = 'details',
  onTabChange,
  expand,
  references,
  ask,
  edit,
}) {
  const color = node ? categoryColor(node.category) : null
  const showTabs = typeof onTabChange === 'function'

  return (
    <aside className="panel">
      {showTabs && (
        <div className="sidebar-tabs" role="tablist" aria-label="เครื่องมือ AI และรายละเอียด">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'details'}
            className={`sidebar-tab ${activeTab === 'details' ? 'sidebar-tab-active' : ''}`}
            onClick={() => onTabChange('details')}
          >
            <BookOpen size={15} aria-hidden="true" />
            <span>รายละเอียด</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'ask'}
            className={`sidebar-tab ${activeTab === 'ask' ? 'sidebar-tab-active' : ''}`}
            onClick={() => onTabChange('ask')}
          >
            <MessageCircle size={15} aria-hidden="true" />
            <span>ถาม AI</span>
          </button>
          {edit && (
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === 'edit'}
              className={`sidebar-tab ${activeTab === 'edit' ? 'sidebar-tab-active' : ''}`}
              onClick={() => onTabChange('edit')}
            >
              <Sparkles size={15} aria-hidden="true" />
              <span>แก้ด้วย AI</span>
            </button>
          )}
        </div>
      )}

      {activeTab === 'ask' && ask ? (
        <NodeAskTab roadmap={roadmap} node={node} ask={ask} />
      ) : activeTab === 'edit' && edit ? (
        <EditPanel {...edit} embedded />
      ) : !node ? (
        <>
          <section className="panel-section">
            <p className="panel-label">เป้าหมายการเรียนรู้</p>
            <h2 className="h3">{roadmap?.title}</h2>
            {roadmap?.description && <p className="body">{roadmap.description}</p>}
          </section>
          <PlanGrounding grounding={roadmap?.grounding} />
          <div className="panel-owl-hint" role="status">
            <PinkOwlMascot mood="point" size={56} />
            <span>กดที่หัวข้อในแผนเพื่อดูคำอธิบาย ที่มา หรือถาม AI เจาะลึกทีละหัวข้อได้เลย</span>
          </div>
          {showTabs && ask && (
            <button
              type="button"
              className="btn btn-primary btn-block"
              onClick={() => onTabChange('ask')}
            >
              <MessageCircle size={16} aria-hidden="true" />
              ถาม AI เกี่ยวกับ Roadmap นี้
            </button>
          )}
        </>
      ) : (
        <>
          <section className="panel-section panel-current-step">
            <p className="panel-label">หัวข้อที่กำลังดู</p>
            <div className="chips">
              {node.category && (
                <span className="chip" style={{ color, borderColor: color }}>
                  {categoryLabel(node.category)}
                </span>
              )}
              <span className="chip">{mainIndex ? `หัวข้อที่ ${mainIndex}` : 'หัวข้อย่อย'}</span>
            </div>
            <h2 className="h3">{node.label}</h2>
            {node.description ? (
              <p className="body">{node.description}</p>
            ) : (
              <div className="panel-empty-state" role="status">
                <BookOpen aria-hidden="true" />
                <span>หัวข้อนี้ยังไม่มีคำอธิบาย</span>
              </div>
            )}
          </section>

          {showTabs && ask && (
            <button
              type="button"
              className="btn btn-primary btn-block"
              onClick={() => onTabChange('ask')}
            >
              <MessageCircle size={16} aria-hidden="true" />
              ถาม AI เกี่ยวกับหัวข้อนี้
            </button>
          )}

          <Sources sources={node.sources} />

          {childCount > 0 && <p className="hint">มีหัวข้อย่อย {childCount} หัวข้อแตกออกจากหัวข้อนี้</p>}

          {expand && (
            <section className="panel-footer panel-next-action">
              <p className="panel-label">การดำเนินการถัดไป</p>
              {typeof expand.onToggleWeb === 'function' && (
                <label className="ask-web-toggle">
                  <input
                    type="checkbox"
                    checked={Boolean(expand.includeWeb)}
                    disabled={expand.busy || references?.busy}
                    onChange={(e) => expand.onToggleWeb(e.target.checked)}
                  />
                  <span>ค้นหาแหล่งอ้างอิงจากเว็บเพิ่มเติมตอนขยายด้วย</span>
                </label>
              )}
              <button
                type="button"
                className="btn btn-outline-accent btn-block"
                disabled={Boolean(expand.disabledReason) || expand.busy || references?.busy}
                onClick={expand.onExpand}
              >
                <Plus />
                {expand.busy ? 'กำลังขยาย…' : expand.exempt ? 'ขยายหัวข้อนี้' : `ขยายหัวข้อนี้ · ${expand.cost} แต้ม`}
              </button>
              {references && (
                <button
                  type="button"
                  className="btn btn-block"
                  disabled={Boolean(references.disabledReason) || references.busy || expand.busy}
                  onClick={references.onFind}
                >
                  <Globe size={16} aria-hidden="true" />
                  {references.busy ? 'กำลังค้นหาแหล่งอ้างอิง…' : 'ค้นหาแหล่งอ้างอิงเพิ่ม (ฟรี)'}
                </button>
              )}
              {expand.busy || references?.busy ? (
                <div className="panel-owl-hint" role="status">
                  <PinkOwlMascot mood="map" size={56} label="น้องฮูกกำลังค้นข้อมูล" />
                  <span>
                    {references?.busy
                      ? 'AI กำลังค้นหาเอกสารและเว็บไซต์อ้างอิงเพิ่มเติมสำหรับหัวข้อนี้'
                      : 'AI กำลังค้นแหล่งความรู้และแตกหัวข้อย่อย ใช้เวลาประมาณครึ่งนาที'}
                  </span>
                </div>
              ) : (
                <p className="hint center">
                  {expand.disabledReason || 'AI แตกหัวข้อนี้เป็นหัวข้อย่อยได้ลึกถึง 5 ชั้น พร้อมค้นแหล่งอ้างอิงเพิ่มได้ทุกหัวข้อ'}
                </p>
              )}
            </section>
          )}
        </>
      )}
    </aside>
  )
}
