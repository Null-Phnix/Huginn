PEP 8 – Style Guide for Python Code

# PEP 8 – Style Guide for Python Code

Author:
:   Guido van Rossum <guido at python.org>,
    Barry Warsaw <barry at python.org>,
    Alyssa Coghlan <ncoghlan at gmail.com>

Status:
:   Active

Type:
:   Process

Created:
:   05-Jul-2001

Post-History:
:   05-Jul-2001, 01-Aug-2013

---

Table of Contents

- Introduction
- A Foolish Consistency is the Hobgoblin of Little Minds
- Code Lay-out
  - Indentation
  - Tabs or Spaces?
  - Maximum Line Length
  - Should a Line Break Before or After a Binary Operator?
  - Blank Lines
  - Source File Encoding
  - Imports
  - Module Level Dunder Names
- String Quotes
- Whitespace in Expressions and Statements
  - Pet Peeves
  - Other Recommendations
- When to Use Trailing Commas
- Comments
  - Block Comments
  - Inline Comments
  - Documentation Strings
- Naming Conventions
  - Overriding Principle
  - Descriptive: Naming Styles
  - Prescriptive: Naming Conventions
    - Names to Avoid
    - ASCII Compatibility
    - Package and Module Names
    - Class Names
    - Type Variable Names
    - Exception Names
    - Global Variable Names
    - Function and Variable Names
    - Function and Method Arguments
    - Method Names and Instance Variables
    - Constants
    - Designing for Inheritance
  - Public and Internal Interfaces
- Programming Recommendations
  - Function Annotations
  - Variable Annotations
- References
- Copyright

## Introduction

This document gives coding conventions for the Python code comprising
the standard library in the main Python distribution. Please see the
companion informational PEP describing [style guidelines for the C code
in the C implementation of Python](https://en.wikipedia.org/pep-0007/ "PEP 7 – Style Guide for C Code").

This document and [PEP 257](https://en.wikipedia.org/pep-0257/ "PEP 257 – Docstring Conventions") (Docstring Conventions) were adapted from

## A Foolish Consistency is the Hobgoblin of Little Minds

One of Guido’s key insights is that code is read much more often than
it is written. The guidelines provided here are intended to improve
the readability of code and make it consistent across the wide
spectrum of Python code. As [PEP 20](https://en.wikipedia.org/pep-0020/ "PEP 20 – The Zen of Python") says, “Readability counts”.

A style guide is about consistency. Consistency with this style guide

## Code Lay-out

### Indentation

Use 4 spaces per indentation level.

Continuation lines should align wrapped elements either vertically
using Python’s implicit line joining inside parentheses, brackets and
braces, or using a *hanging indent* [1]. When using a hanging
indent the following should be considered; there should be no
arguments on the first line and further indentation should be used to
clearly distinguish itself as a continuation line:

```
# Correct:

# Aligned with opening delimiter.

### Tabs or Spaces?

Spaces are the preferred indentation method.

Tabs should be used solely to remain consistent with code that is
already indented with tabs.

Python disallows mixing tabs and spaces for indentation.

### Maximum Line Length

Limit all lines to a maximum of 79 characters.

For flowing long blocks of text with fewer structural restrictions
(docstrings or comments), the line length should be limited to 72
characters.

Limiting the required editor window width makes it possible to have
several files open side by side, and works well when using code
review tools that present the two versions in adjacent columns.

The default wrapping in most tools disrupts the visual structure of the
code, making it more difficult to understand. The limits are chosen to
avoid wrapping in editors with the window width set to 80, even
if the tool places a marker glyph in the final column when wrapping
lines. Some web based tools may not offer dynamic line wrapping at all.

Some teams strongly prefer a longer line length. For code maintained
exclusively or primarily by a team that can reach agreement on this
issue, it is okay to increase the line length limit up to 99 characters,
provided that comments and docstrings are still wrapped at 72
characters.

The Python standard library is conservative and requires limiting
lines to 79 characters (and docstrings/comments to 72).

The preferred way of wrapping long lines is by using Python’s implied
line continuation inside parentheses, brackets and braces. Long lines
can be broken over multiple lines by wrapping expressions in
parentheses. These should be used in preference to using a backslash
for line continuation.

Backslashes may still be appropriate at times. For example, long,
multiple `with`-statements could not use implicit continuation
before Python 3.10, so backslashes were acceptable for that case:

```
with open('/path/to/some/file/you/want/to/read') as file_1, \
     open('/path/to/some/file/being/written', 'w') as file_2:
    file_2.write(file_1.read())
```

(See the previous discussion on multiline if-statements for further
thoughts on the indentation of such multiline `with`-statements.)

Another such case is with `assert` statements.

Make sure to indent the continued line appropriately.

### Should a Line Break Before or After a Binary Operator?

For decades the recommended style was to break after binary operators.
But this can hurt readability in two ways: the operators tend to get
scattered across different columns on the screen, and each operator is
moved away from its operand and onto the previous line. Here, the eye
has to do extra work to tell which items are added and which are
subtracted:

```
# Wrong:
# operators sit far away from their operands

### Blank Lines

Surround top-level function and class definitions with two blank
lines.

Method definitions inside a class are surrounded by a single blank
line.

Extra blank lines may be used (sparingly) to separate groups of
related functions. Blank lines may be omitted between a bunch of
related one-liners (e.g. a set of dummy implementations).

Use blank lines in functions, sparingly, to indicate logical sections.

Python accepts the control-L (i.e. ^L) form feed character as

### Source File Encoding

Code in the core Python distribution should always use UTF-8, and should not
have an encoding declaration.

In the standard library, non-UTF-8 encodings should be used only for
test purposes. Use non-ASCII characters sparingly, preferably only to
denote places and human names. If using non-ASCII characters as data,
avoid noisy Unicode characters like z̯̯͡a̧͎̺l̡͓̫g̹̲o̡̼̘ and byte order
marks.

All identifiers in the Python standard library MUST use ASCII-only

### Imports

- Imports should usually be on separate lines:

  ```
  # Correct:
  import os
  import sys
  ```

  ```
  # Wrong:
  import sys, os
  ```

  It’s okay to say this though:

  ```
  # Correct:
  from subprocess import Popen, PIPE
  ```
- Imports are always put at the top of the file, just after any module
  comments and docstrings, and before module globals and constants.

  Imports should be grouped in the following order:

  1. Standard library imports.

### Module Level Dunder Names

Module level “dunders” (i.e. names with two leading and two trailing
underscores) such as `__all__`, `__author__`, `__version__`,
etc. should be placed after the module docstring but before any import
statements *except* `from __future__` imports. Python mandates that
future-imports must appear in the module before any other code except
docstrings:

```
"""This is the example module.

This module does stuff.
"""

from __future__ import barry_as_FLUFL

## String Quotes

In Python, single-quoted strings and double-quoted strings are the
same. This PEP does not make a recommendation for this. Pick a rule
and stick to it. When a string contains single or double quote
characters, however, use the other one to avoid backslashes in the
string. It improves readability.

For triple-quoted strings, always use double quote characters to be

## Whitespace in Expressions and Statements

### Pet Peeves

Avoid extraneous whitespace in the following situations:

- Immediately inside parentheses, brackets or braces:

  ```
  # Correct:
  spam(ham[1], {eggs: 2})
  ```

  ```
  # Wrong:
  spam( ham[ 1 ], { eggs: 2 } )
  ```
- Between a trailing comma and a following close parenthesis:

  ```
  # Correct:
  foo = (0,)
  ```

  ```
  # Wrong:
  bar = (0, )
  ```
- Immediately before a comma, semicolon, or colon:

  ```
  # Correct:
  if x == 4: print(x, y); x, y = y, x
  ```

  ```

### Other Recommendations

- Avoid trailing whitespace anywhere. Because it’s usually invisible,
  it can be confusing: e.g. a backslash followed by a space and a
  newline does not count as a line continuation marker. Some editors
  don’t preserve it and many projects (like CPython itself) have
  pre-commit hooks that reject it.
- Always surround these binary operators with a single space on either
  side: assignment (`=`), augmented assignment (`+=`, `-=`

## When to Use Trailing Commas

Trailing commas are usually optional, except they are mandatory when
making a tuple of one element. For clarity, it is recommended to
surround the latter in (technically redundant) parentheses:

```
# Correct:
FILES = ('setup.cfg',)
```

```
# Wrong:
FILES = 'setup.cfg',
```

When trailing commas are redundant, they are often helpful when a
version control system is used, when a list of values, arguments or

## Comments

Comments that contradict the code are worse than no comments. Always
make a priority of keeping the comments up-to-date when the code
changes!

Comments should be complete sentences. The first word should be
capitalized, unless it is an identifier that begins with a lower case
letter (never alter the case of identifiers!).

Block comments generally consist of one or more paragraphs built out of
complete sentences, with each sentence ending in a period.

### Block Comments

Block comments generally apply to some (or all) code that follows
them, and are indented to the same level as that code. Each line of a
block comment starts with a `#` and a single space (unless it is
indented text inside the comment).

Paragraphs inside a block comment are separated by a line containing a
single `#`.

### Inline Comments

Use inline comments sparingly.

An inline comment is a comment on the same line as a statement.
Inline comments should be separated by at least two spaces from the
statement. They should start with a # and a single space.

Inline comments are unnecessary and in fact distracting if they state
the obvious. Don’t do this:

```
x = x + 1                 # Increment x
```

But sometimes, this is useful:

```
x = x + 1                 # Compensate for border
```

### Documentation Strings

Conventions for writing good documentation strings
(a.k.a. “docstrings”) are immortalized in [PEP 257](https://en.wikipedia.org/pep-0257/ "PEP 257 – Docstring Conventions").

- Write docstrings for all public modules, functions, classes, and
  methods. Docstrings are not necessary for non-public methods, but
  you should have a comment that describes what the method does. This
  comment should appear after the `def` line.

## Naming Conventions

The naming conventions of Python’s library are a bit of a mess, so
we’ll never get this completely consistent – nevertheless, here are
the currently recommended naming standards. New modules and packages
(including third party frameworks) should be written to these
standards, but where an existing library has a different style,
internal consistency is preferred.

### Overriding Principle

Names that are visible to the user as public parts of the API should
follow conventions that reflect usage rather than implementation.

### Descriptive: Naming Styles

There are a lot of different naming styles. It helps to be able to
recognize what naming style is being used, independently from what
they are used for.

The following naming styles are commonly distinguished:

- `b` (single lowercase letter)
- `B` (single uppercase letter)
- `lowercase`
- `lower_case_with_underscores`
- `UPPERCASE`
- `UPPER_CASE_WITH_UNDERSCORES`
- `CapitalizedWords` (or CapWords, or CamelCase – so named because

### Prescriptive: Naming Conventions

#### Names to Avoid

Never use the characters ‘l’ (lowercase letter el), ‘O’ (uppercase
letter oh), or ‘I’ (uppercase letter eye) as single character variable
names.

In some fonts, these characters are indistinguishable from the
numerals one and zero. When tempted to use ‘l’, use ‘L’ instead.

#### ASCII Compatibility

Identifiers used in the standard library must be ASCII compatible
as described in the
[policy section](https://en.wikipedia.org/pep-3131/#policy-specification "PEP 3131 – Supporting Non-ASCII Identifiers § Policy Specification")
of [PEP 3131](https://en.wikipedia.org/pep-3131/ "PEP 3131 – Supporting Non-ASCII Identifiers").

#### Package and Module Names

Modules should have short, all-lowercase names. Underscores can be
used in the module name if it improves readability. Python packages
should also have short, all-lowercase names, although the use of
underscores is discouraged.

When an extension module written in C or C++ has an accompanying
Python module that provides a higher level (e.g. more object oriented)
interface, the C/C++ module has a leading underscore
(e.g. `_socket`).

#### Class Names

Class names should normally use the CapWords convention.

The naming convention for functions may be used instead in cases where
the interface is documented and used primarily as a callable.

Note that there is a separate convention for builtin names: most builtin
names are single words (or two words run together), with the CapWords
convention used only for exception names and builtin constants.

#### Type Variable Names

Names of type variables introduced in [PEP 484](https://en.wikipedia.org/pep-0484/ "PEP 484 – Type Hints") should normally use CapWords
preferring short names: `T`, `AnyStr`, `Num`. It is recommended to add
suffixes `_co` or `_contra` to the variables used to declare covariant
or contravariant behavior correspondingly:

```
from typing import TypeVar

VT_co = TypeVar('VT_co', covariant=True)
KT_contra = TypeVar('KT_contra', contravariant=True)
```

#### Exception Names

Because exceptions should be classes, the class naming convention
applies here. However, you should use the suffix “Error” on your
exception names (if the exception actually is an error).

#### Global Variable Names

(Let’s hope that these variables are meant for use inside one module
only.) The conventions are about the same as those for functions.

Modules that are designed for use via `from M import *` should use
the `__all__` mechanism to prevent exporting globals, or use the
older convention of prefixing such globals with an underscore (which
you might want to do to indicate these globals are “module
non-public”).

#### Function and Variable Names

Function names should be lowercase, with words separated by
underscores as necessary to improve readability.

Variable names follow the same convention as function names.

mixedCase is allowed only in contexts where that’s already the
prevailing style (e.g. threading.py), to retain backwards
compatibility.

#### Function and Method Arguments

Always use `self` for the first argument to instance methods.

Always use `cls` for the first argument to class methods.

If a function argument’s name clashes with a reserved keyword, it is
generally better to append a single trailing underscore rather than
use an abbreviation or spelling corruption. Thus `class_` is better
than `clss`. (Perhaps better is to avoid such clashes by using a
synonym.)

#### Method Names and Instance Variables

Use the function naming rules: lowercase with words separated by
underscores as necessary to improve readability.

Use one leading underscore only for non-public methods and instance
variables.

To avoid name clashes with subclasses, use two leading underscores to
invoke Python’s name mangling rules.

Python mangles these names with the class name: if class Foo has an
attribute named `__a`, it cannot be accessed by `Foo.__a`. (An

#### Constants

Constants are usually defined on a module level and written in all
capital letters with underscores separating words. Examples include
`MAX_OVERFLOW` and `TOTAL`.

#### Designing for Inheritance

Always decide whether a class’s methods and instance variables
(collectively: “attributes”) should be public or non-public. If in
doubt, choose non-public; it’s easier to make it public later than to
make a public attribute non-public.

Public attributes are those that you expect unrelated clients of your
class to use, with your commitment to avoid backwards incompatible
changes. Non-public attributes are those that are not intended to be

### Public and Internal Interfaces

Any backwards compatibility guarantees apply only to public interfaces.
Accordingly, it is important that users be able to clearly distinguish
between public and internal interfaces.

Documented interfaces are considered public, unless the documentation
explicitly declares them to be provisional or internal interfaces exempt
from the usual backwards compatibility guarantees. All undocumented
interfaces should be assumed to be internal.

## Programming Recommendations

- Code should be written in a way that does not disadvantage other
  implementations of Python (PyPy, Jython, IronPython, Cython, Psyco,
  and such).

  For example, do not rely on CPython’s efficient implementation of
  in-place string concatenation for statements in the form `a += b`
  or `a = a + b`. This optimization is fragile even in CPython (it
  only works for some types) and isn’t present at all in implementations

### Function Annotations

With the acceptance of [PEP 484](https://en.wikipedia.org/pep-0484/ "PEP 484 – Type Hints"), the style rules for function
annotations have changed.

- Function annotations should use [PEP 484](https://en.wikipedia.org/pep-0484/ "PEP 484 – Type Hints") syntax (there are some
  formatting recommendations for annotations in the previous section).
- The experimentation with annotation styles that was recommended
  previously in this PEP is no longer encouraged.

### Variable Annotations

[PEP 526](https://en.wikipedia.org/pep-0526/ "PEP 526 – Syntax for Variable Annotations") introduced variable annotations. The style recommendations for them are
similar to those on function annotations described above:

- Annotations for module level variables, class and instance variables,
  and local variables should have a single space after the colon.
- There should be no space before the colon.

## References

## Copyright

This document has been placed in the public domain.
