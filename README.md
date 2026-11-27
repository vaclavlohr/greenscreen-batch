# Hromadné odstranění zeleného pozadí z fotografií

Skript zpracuje jednu fotografii nebo celou složku lokálně. Podporuje JPEG, PNG, WebP, TIFF a BMP. Výstupem je PNG s průhledným pozadím v původním rozlišení po zohlednění orientace fotografie. Barevná maska ponechá běžné popředí, například koberec, a změkčí přechod na hranách.

## Aplikace pro Windows

Stáhněte [Greenscreen.exe pro Windows 10 a 11 (x64)](https://github.com/vaclavlohr/greenscreen-batch/releases/download/v1.0.0/Greenscreen.exe) a spusťte ji dvojklikem. Python ani připojení k internetu nejsou pro práci s fotografiemi potřeba. Program je bez digitálního podpisu.

1. Přidejte jednotlivé fotografie nebo celou složku. Každá fotografie má vlastní nastavení a výběry.
2. Pro nepravidelný pruh nad plátnem zvolte **Mnohoúhelník** a klikejte na jeho vrcholy v náhledu. Dokončete ho pravým tlačítkem nebo klávesou Enter. Pro jednoduché plochy použijte **Obdélník** a tažení myší. Oblasti můžete přidávat opakovaně.
3. Přepínačem **Originál** porovnejte výsledek s původní fotkou. Dolaďte parametry klíčování a případně je použijte u všech snímků. Ručně označené oblasti přitom zůstanou u jednotlivých fotografií.
4. Zvolte průhledné, jednobarevné nebo obrazové pozadí. Potom vyberte **Exportovat tuto fotku** nebo **Exportovat vše** a určete cílovou složku.

Přepínač **Odstranit zelenou** lze vypnout, pokud chcete měnit pouze ručně označené oblasti. Klávesa Esc zruší rozpracovaný výběr. Aplikace exportuje nové PNG v plném rozlišení a k názvu přidá `-bez-pozadi`. Při opakovaném exportu přidá číselnou příponu. Výběry jsou dostupné po dobu otevření aplikace.

## Spuštění ze zdrojového kódu

Je potřeba Python 3.10 nebo novější. Příkazy spusť ve složce s repozitářem. Ve Windows lze místo `python` použít `py`.

```sh
python -m pip install -r requirements.txt
python greenscreen_gui.py
```

## Příkazová řádka

Zpracování celé složky `fotky` s uložením do `vysledek`:

```sh
python greenscreen.py fotky vysledek
```

Pro snímky z ukázkového záběru odstraň i horních 5 % fotografie. Tím zmizí stěna viditelná nad zeleným plátnem. Tuto volbu použij u série se stejným záběrem, kde do horního pruhu nic z popředí nezasahuje.

```sh
python greenscreen.py fotky vysledek --clear-top 5
```

Ukázka na jednom souboru s náhradním pozadím:

```sh
python greenscreen.py "moje fotka.jpg" kontrola --clear-top 5 --background "#f5f5f5"
python greenscreen.py "moje fotka.jpg" kontrola-foto --clear-top 5 --background-image pozadi.jpg
```

Fotografii pro náhradní pozadí skript zvětší nebo zmenší a ořízne ze středu tak, aby vyplnila celý výstup. `--recursive` zachová strukturu podsložek. Existující výstupy se přeskočí, pokud nepoužiješ `--overwrite`.

## Doladění série

| Projev | Nastavení |
| --- | --- |
| Ve stínech zůstává zelené plátno | Zkus snížit `--strong-green` z `45` na `35`. |
| Okraj postavy nebo koberce je příliš průhledný | Zkus zvýšit `--soft-green` z `8` na `12`. |
| Okraj má zelený odlesk | Zvyš `--spill` z `0.85` k `1`. |

Před zpracováním celé složky porovnej několik rozdílně osvětlených záběrů na světlém i tmavém podkladu. Výrazně zelené části popředí budou také průhledné. Pro takové záběry je potřeba samostatná ochranná maska nebo ruční dočištění.
