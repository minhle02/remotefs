# Documentation rules


## Implementation phase

Each phase of implementation, shall add the following folder for that phase

- <02-digit-number>_<short_name_snake_case>/

### 1. Design docs: DESIGN.md, cover the following:
- Short summary of what you're going to do:
  - Reason for this change, tabular format, showing as-is/to-be. Each row is a short, concise description
  - The philosophy: a list of concise, short bullet points that describe the best practices for implementation. Only say what practice, not on how or why. Subsequent design sections shall follow thse points
- High level design (Sequence Diagram or Flow diagram): Showing the data flow between entities (class / file / or logical group). Only consider "Major class", internal class / structure shall not appear as entity, unless they're neccessary
- Low level design (Class diagram)
- Pseudo code 
- Files to change
  - Show which file you're going to modify / add new
  - In each file, show what you're going to add
- Verification plans:
  - Prefer unittests with fake over mock.
  - In case of need browser testing, ask user to do it specifically, don't open any browser by yourself, unless the user agree

### 2. (Only for UI change) UI Design: ui-mockup/index.html
- Add UI Design as self-contained HTML in the ui-mockup/index.html
- CSS / JS files can be in ui-mockup/
- The reason is for predictable Mockup, commit with the repository
- However, you can use Artifact Design feature, just save the HTML to here, so I can commit and share with the team.
