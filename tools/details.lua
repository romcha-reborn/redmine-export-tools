-- Pandoc Lua-фильтр: превращает наши <div class="details" data-summary="...">
-- (свёрнутые блоки {{collapse}} из Redmine) в <details><summary>…</summary>…</details>.
function Div(el)
  if el.classes:includes('details') then
    local summary = el.attributes['data-summary'] or 'Подробнее'
    local out = pandoc.List()
    out:insert(pandoc.RawBlock('html', '<details>\n<summary>' .. summary .. '</summary>\n'))
    out:extend(el.content)
    out:insert(pandoc.RawBlock('html', '</details>'))
    return out
  end
end
