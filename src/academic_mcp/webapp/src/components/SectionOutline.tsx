import type { ArticleSection } from '../api/article'

interface Props {
  sections: ArticleSection[]
  onSelect: (charStart: number, id: string) => void
  activeChar?: number | null
}

export function SectionOutline({ sections, onSelect, activeChar }: Props) {
  if (sections.length === 0) return null
  return (
    <nav className="outline" aria-label="Sections">
      <strong>Contents</strong>
      <ol>
        {sections.map((sec) => {
          const active = activeChar != null && activeChar >= sec.char_start && activeChar < sec.char_end
          return (
            <li key={sec.char_start} className={sec.level >= 3 ? 'l3' : sec.level === 2 ? 'l2' : undefined}>
              <button
                type="button"
                className={active ? 'linkbutton active' : 'linkbutton'}
                style={{ textAlign: 'left' }}
                onClick={() => onSelect(sec.char_start, `sec-${sec.char_start}`)}
              >
                {sec.title}
              </button>
            </li>
          )
        })}
      </ol>
    </nav>
  )
}
