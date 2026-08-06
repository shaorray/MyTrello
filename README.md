# MyTrello

A lightweight Trello-like kanban board web app. Single HTML file, no build — just open it.

## Features

- **Boards** — multiple boards, switch between them
- **Lists** — drag to reorder, rename inline, color customize, duplicate, archive, delete
- **Cards** — drag between lists, click to open detail modal
  - Title, description, labels (9 preset colors), due date, priority
  - Checklists with progress tracking
  - Archive / delete
- **Drag & Drop** — both cards and lists are reorderable via drag
- **Persistence** — localStorage (no backend needed)
- **Export / Import** — JSON backup/restore
- **Archive** — archived cards can be restored or permanently deleted

## Usage

Open `index.html` in any browser. Data is stored in localStorage.

## Shortcuts

- `Enter` in card textarea → add card
- `Enter` in list input → add list
- `Esc` → close any modal/menu

## File Structure

```
MyTrello/
├── index.html   # The entire app (HTML + CSS + JS)
└── README.md
```