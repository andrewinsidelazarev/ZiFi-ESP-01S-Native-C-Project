; Минимальный набор API Wild Commander v1.01 для плагина ZiFi FTP.

WC_API      equ #6006
WC_PAGE2    equ #6002
WC_PAGE3    equ #6003

FN_MNGC_PL  equ #00
FN_PRWOW    equ #01
FN_RRESB    equ #02
FN_TXTPR    equ #0B
FN_GEDPL    equ #0F
FN_ESC      equ #17
FN_LOAD512  equ #30
FN_SAVE512  equ #31
FN_STREAM   equ #39
FN_ADIR     equ #38
FN_FINDNEXT equ #3A
FN_FENTRY   equ #3B
FN_GFILE    equ #3E
FN_GDIR     equ #3F
FN_MKFILE   equ #48
FN_MKDIR    equ #49
FN_RENAME   equ #4A
FN_DELETE   equ #4B
FN_INT_PL   equ #56

; Специальные селекторы STREAM.
STREAM_CLONE equ #FE
STREAM_ROOT  equ #FF
