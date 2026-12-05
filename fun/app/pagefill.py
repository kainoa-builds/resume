"""Make a tailored resume use the whole page.

The sb2nov layout is `\\raggedbottom`, so any spare room ends up as an empty
strip at the bottom of the page. `add_page_fill` adds a small LaTeX block that
spreads that spare room across the gaps between sections, roles and bullets
instead. It is pure layout (no AI call, one normal compile):

- only up to MAX_FILL of the page height is spread out, so a short resume
  doesn't get huge gaps (the rest stays at the bottom);
- the gaps can also shrink a little, which helps a resume that runs a few
  lines long stay on one page.

The block is inserted once, right before \\begin{document}. If the person
deletes it while editing the .tex, it stays off for that file.
"""

from __future__ import annotations

MARK = "% --- TAILOR: fill page ---"
END_MARK = "% --- end TAILOR: fill page ---"

# Most spare room (as a share of the text height) that gets spread out.
MAX_FILL = "0.15"

PAGE_FILL_BLOCK = rf"""{MARK}
% Spread spare room at the bottom of the page across the gaps between
% sections, roles and bullets, so the resume uses the whole page. At most
% \tailormaxfill is spread out; the rest stays at the bottom. Added by Tailor;
% delete this block to turn it off.
\newlength{{\tailormaxfill}}\setlength{{\tailormaxfill}}{{{MAX_FILL}\textheight}}
\newlength{{\tailorleft}}
\flushbottom
\titlespacing*{{\section}}{{0pt}}{{3.5ex plus 3fill minus .5ex}}{{2.3ex plus .2ex}}
\setlist[itemize,1]{{before={{\addtolength{{\itemsep}}{{0pt plus 2fill}}}}}}
\setlist[itemize,2]{{before={{\addtolength{{\itemsep}}{{0pt plus 1fill}}}}}}
\AtEndDocument{{\par\penalty10000\relax
  \setlength{{\tailorleft}}{{\dimexpr\pagegoal-\pagetotal\relax}}%
  \ifdim\pagegoal<\maxdimen\ifdim\tailorleft>\tailormaxfill
    \vspace*{{\dimexpr\tailorleft-\tailormaxfill\relax}}\fi\fi}}
{END_MARK}
"""


def add_page_fill(tex: str) -> str:
    """Return `tex` with the page-fill block added (no-op if already there or unsupported)."""
    if MARK in tex or "\\begin{document}" not in tex:
        return tex
    preamble = tex.split("\\begin{document}", 1)[0]
    # The block uses titlesec (\titlespacing) and enumitem (\setlist); skip
    # documents that don't load them rather than break the compile.
    if "titlesec" not in preamble or "enumitem" not in preamble:
        return tex
    return tex.replace("\\begin{document}", PAGE_FILL_BLOCK + "\n\\begin{document}", 1)
