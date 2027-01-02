# Fonts

Noto Sans KR, for the files that have to bring their font along. Under the SIL Open Font
License, see `OFL.txt`.

Cut from the variable font of <https://github.com/google/fonts>, at commit
`b38c5c93af322c45f633e17ac440ec1e6c94d489`, `ofl/notosanskr/NotoSansKR[wght].ttf`
(sha256 `194018e6b2b293a7964f037b25c0249ce1418bc9ab3c971060a03aa57861e252`), with fonttools
4.69.1:

    fonttools varLib.instancer "NotoSansKR[wght].ttf" wght=400 --update-name-table -o NotoSansKR-Regular.ttf
    fonttools varLib.instancer "NotoSansKR[wght].ttf" wght=700 --update-name-table -o NotoSansKR-Bold.ttf
