// Copyright 2026 Octoprox Authors
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Info } from 'lucide-react'
import { cn } from '../../utils/cn'

const BUBBLE_WIDTH = 256
const MARGIN = 8
const GAP = 6
const CLOSE_DELAY = 120

/**
 * A small info icon that reveals a short explanation on hover, keyboard focus or a tap.
 * Sits next to a control's label; the label itself stays to one line.
 *
 * Only a mouse opens it on hover, and a press does not open it on focus: a tap
 * also fires hover and focus before its click, which would open the bubble and
 * then toggle it shut. A tap anywhere else closes it, since a tapped button is
 * not always focused (Safari), so blur alone may never come. On a touch screen
 * it takes taps in a 44 px square around the icon, except where a control laid
 * out after it, such as the input under a label, reaches into that square. One
 * laid out before it, such as a select just above the label, loses to it the
 * few pixels of its edge that the square reaches into.
 *
 * The bubble is portalled to the document body and positioned with fixed
 * coordinates, so scrolling containers such as the docked inspector cannot
 * clip it, and it is shifted to stay inside the viewport. It opens below the
 * icon, else above when it fits there, else on the roomier side scrolling
 * inside; a press on it, or the mouse moving onto it, keeps it open.
 */
export function InfoTip({ children, className, label = 'More information' }: { children: ReactNode; className?: string; label?: string }) {
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState<{ left: number; top: number; maxHeight: number } | null>(null)
  const buttonRef = useRef<HTMLButtonElement>(null)
  const bubbleRef = useRef<HTMLSpanElement>(null)
  // A press under way: the focus it brings is not keyboard focus, and its click decides.
  const pressed = useRef(false)
  const closeTimer = useRef(0)
  const id = useId()

  useEffect(() => () => window.clearTimeout(closeTimer.current), [])

  useEffect(() => {
    if (!open) return
    const close = (e: PointerEvent) => {
      const target = e.target as Node
      if (!buttonRef.current?.contains(target) && !bubbleRef.current?.contains(target)) setOpen(false)
    }
    document.addEventListener('pointerdown', close)
    return () => document.removeEventListener('pointerdown', close)
  }, [open])

  useLayoutEffect(() => {
    if (!open) { setPos(null); return }
    const place = () => {
      const rect = buttonRef.current?.getBoundingClientRect()
      const bubble = bubbleRef.current
      if (!rect || !bubble) return
      const left = Math.min(Math.max(MARGIN, rect.left + rect.width / 2 - BUBBLE_WIDTH / 2), window.innerWidth - BUBBLE_WIDTH - MARGIN)
      // The whole bubble, border included, even while a max height cuts it.
      const height = bubble.scrollHeight + bubble.offsetHeight - bubble.clientHeight
      const below = window.innerHeight - MARGIN - rect.bottom - GAP
      const above = rect.top - GAP - MARGIN
      const down = height <= below || (height > above && below >= above)
      const maxHeight = Math.min(down ? below : above, window.innerHeight - 2 * MARGIN)
      const shown = Math.min(height, maxHeight)
      const top = down ? rect.bottom + GAP : rect.top - GAP - shown
      setPos({ left, top: Math.min(Math.max(MARGIN, top), window.innerHeight - MARGIN - shown), maxHeight })
    }
    // The bubble's own scroll moves nothing.
    const onScroll = (e: Event) => { if (e.target !== bubbleRef.current) place() }
    place()
    window.addEventListener('scroll', onScroll, true)
    window.addEventListener('resize', place)
    return () => {
      window.removeEventListener('scroll', onScroll, true)
      window.removeEventListener('resize', place)
    }
  }, [open])

  return (
    <span
      className={cn('inline-flex align-middle', className)}
      // React counts the portalled bubble as inside this span; the delay lets the mouse cross the gap onto it.
      onPointerEnter={(e) => { if (e.pointerType === 'mouse') { window.clearTimeout(closeTimer.current); setOpen(true) } }}
      onPointerLeave={(e) => { if (e.pointerType === 'mouse') closeTimer.current = window.setTimeout(() => setOpen(false), CLOSE_DELAY) }}
    >
      <button
        ref={buttonRef}
        type="button"
        aria-label={label}
        aria-describedby={open ? id : undefined}
        onPointerDown={() => { pressed.current = true }}
        // A press the browser takes over for a scroll ends here, with no click to clear it.
        onPointerCancel={() => { pressed.current = false }}
        onFocus={() => { if (!pressed.current) setOpen(true) }}
        // A press on the bubble focuses it, which is no reason to close.
        onBlur={(e) => { pressed.current = false; if (!bubbleRef.current?.contains(e.relatedTarget as Node | null)) setOpen(false) }}
        onClick={() => { pressed.current = false; setOpen((v) => !v) }}
        // The touch square is an ::after in the icon's grid cell, its margins keeping the cell at the icon's size. Neither
        // it nor the wrapper is positioned, so a control later in the page paints over it and keeps its taps there,
        // while one earlier in the page paints under it.
        className="grid p-0.5 -m-0.5 rounded-sm text-fg-subtle hover:text-fg focus:outline-hidden focus:ring-1 focus:ring-ring pointer-coarse:after:size-11 pointer-coarse:after:-m-[15px] pointer-coarse:after:[grid-area:1/1]"
      >
        <Info className="w-3.5 h-3.5 [grid-area:1/1]" />
      </button>
      {open && createPortal(
        // Hidden until placed, so it never shows at a wrong spot first.
        <span
          ref={bubbleRef}
          id={id}
          role="tooltip"
          tabIndex={-1}
          // React passes a portal's clicks up to the icon's parents, such as a sortable column header.
          onClick={(e) => e.stopPropagation()}
          style={{ position: 'fixed', left: pos?.left ?? 0, top: pos?.top ?? 0, width: BUBBLE_WIDTH, maxHeight: pos?.maxHeight, visibility: pos ? undefined : 'hidden' }}
          className="z-100 block overflow-y-auto overscroll-contain rounded-lg border border-line bg-surface p-2.5 text-xs font-normal leading-relaxed text-fg shadow-lg normal-case outline-hidden"
        >
          {children}
        </span>,
        document.body,
      )}
    </span>
  )
}
