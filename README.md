# Hromadné odstranění zeleného pozadí z fotografií

Skript zpracuje jednu fotografii nebo celou složku lokálně. Podporuje JPEG, PNG, WebP, TIFF a BMP. Výstupem je PNG s průhledným pozadím v původním rozlišení po zohlednění orientace fotografie. Barevná maska ponechá běžné popředí, například koberec, a změkčí přechod na hranách.

## Hromadné zmenšení fotek

[Stáhnout Zmenseni-fotek.exe pro Windows 10 a 11 (x64)](https://github.com/vaclavlohr/greenscreen-batch/releases/download/photo-resizer-v1.0.0/Zmenseni-fotek.exe). Samostatná aplikace funguje lokálně a spouští se dvojklikem. Pro spuštění ze zdrojového kódu použijte `python photo_resizer.py` s nainstalovaným Pillow.

Přidejte více fotek nebo celou složku, zvolte předvolbu jako Full HD (1920 × 1080) nebo zadejte vlastní šířku a výšku. Klikněte na **Zmenšit a uložit…** a vyberte výstupní složku.

| Přizpůsobení | Příklad pro fotku 4000 × 3000 a cíl 1920 × 1080 |
| --- | --- |
| Vejít se do rozměrů | Celá fotka 1440 × 1080. Menší snímky zůstanou v původní velikosti. |
| Přesný rozměr s ořezem | Fotka 1920 × 1080 oříznutá ze středu. Pokud je potřeba, program snímek zvětší. |
| Přesný rozměr s okraji | Celá fotka 1920 × 1080 s doplněnými okraji. Menší snímky zůstanou ve své velikosti uprostřed. |

Výstup může být JPEG, PNG nebo WebP. Automatický režim uloží běžné fotky jako JPEG a snímky s průhledností jako PNG. Zmenšené kopie dostanou rozměry do názvu. Při shodě názvu se přidá pořadové číslo.

## Aplikace pro Windows

Stáhněte [Greenscreen.exe pro Windows 10 a 11 (x64)](https://github.com/vaclavlohr/greenscreen-batch/releases/download/v1.2.0/Greenscreen.exe) a spusťte ji dvojklikem. Python ani připojení k internetu nejsou pro práci s fotografiemi potřeba. Program je bez digitálního podpisu.

1. Přidejte jednotlivé fotografie nebo celou složku. Každá fotografie má vlastní nastavení a výběry.
2. V **Maskách** odstraňte zbytky místnosti. **Mnohoúhelník** dokončete pravým tlačítkem nebo klávesou Enter. **Obdélník** vyznačte tažením myši. Klávesa Esc zruší rozpracovaný výběr.
3. V **Pozadí** vyberte obrázek nebo barvu. Tažením v náhledu obrázek posunete, kolečkem přiblížíte. Tlačítkem **Použít vrstvy u všech** přenesete pozadí a případnou přední vrstvu na zbytek dávky. Ruční masky přitom zůstanou u jednotlivých fotografií.
4. V **Barvách** můžete přizpůsobit jas a teplotu barev popředí. Přepínačem **Originál** porovnáte výsledek se vstupem. Pak použijte **Exportovat tuto fotku** nebo **Exportovat vše**.

Aplikace exportuje PNG v plném rozlišení. K názvu přidá `-bez-pozadi` a při opakovaném exportu i číselnou příponu. Výběry a vrstvy jsou dostupné po dobu otevření aplikace.

U okraje stačí kliknout těsně uvnitř fotky nebo do tmavého prostoru kolem ní. Bod se přichytí k nejbližšímu okraji, případně k rohu. Žlutý bod před kliknutím ukáže jeho polohu. Pokud potřebujete bod pár pixelů uvnitř fotky, podržte při kliknutí Shift.

### Deka, rekvizity a přední vrstva

- **Ohnutý lem deky:** Zvolte **Ořez nad hranou** a naklikejte novou hranu v každém viditelném úseku zvlášť. **Ořez pod hranou** slouží například k odstranění podlahy před dekou.
- **Měkký přechod do pozadí:** V kartě **Masky** vyberte hotovou **Oblast** a nastavte **Prolnutí (%)** posuvníkem nebo číselným polem. Náhled se aktualizuje při změně hodnoty. U odstraněné oblasti prolnutí sahá od obrysu do zachované části fotky. Například `8 %` odpovídá přechodu širokému 58 px u fotky široké 720 px na výšku. Hodnota `0 %` vytvoří ostrou hranu, maximum je `25 %`. Přepínač **Obrysy výběrů** skryje pomocné čáry při kontrole přechodu.
- **Odstranění celé deky:** Vyberte **Ponechat pouze výběr**, naklikejte obrys postav a rekvizit. Pokud jsou oddělené, můžete přidat další výběry. Vnitřní mezery vyznačte pomocí **Odstranit oblast**.
- **Výběr podle barvy:** V kartě **Masky** zvolte **Kouzelná hůlka**, nastavte **Toleranci barvy** a klikněte do oblasti. Vybere se souvislá plocha odpovídající barvě pod kurzorem na původní fotce. S nižší tolerancí vyberete užší rozsah odstínů. Na deku s více odstíny můžete kliknout opakovaně a postupně odebrat její části. Pokud výběr přesáhne do oblečení, vezměte ho zpět a snižte toleranci před dalším kliknutím. **Obnovit z původní fotky** vrátí obraz z načteného vstupu i přes dřívější masku. Na již průhledném vstupu lze obnovit oblasti, které v něm ještě obsahují obraz.
- **Tmavé plátno a zelené rekvizity:** Na původní fotografii zapněte podle potřeby **Citlivější klíčování ve stínu**. Pláštěnku nebo část deštníku označte jako **Chránit před klíčováním**. Pod `100 %` se v označené oblasti částečně prolne původní obraz s výsledkem klíčování. Režim **Automaticky** u vstupu s průhledností klíčování přeskočí. Pro dohledání zbytků lze zvolit **Zapnuto**. Pro obnovení již odstraněných detailů otevřete původní fotografii.
- **Zelený lem na vlasech a kožešině:** V kartě **Klíčování** nastavte **Korekce lemu – šířka (%)** nejprve na `1,5 %` (v poli zadejte `1.5`) a **Potlačení odlesku** na `100 %`. Pokud zůstane žlutozelený okraj, zapněte **Barvu lemu odvodit z popředí** a zkuste šířku `2.5` %. Program odvodí barevnou korekci podle blízkých plně krytých pixelů uvnitř obrysu. Korekce zachovává průhlednost a funguje i na již vyklíčovaných obrázcích. Nastavením šířky `0 %` ji vypnete.
- **Voda před plameňákem, mlha nebo sníh:** Vedle pozadí načtěte průhledné PNG přes **Přidat vrstvu před fotku**. Pro vzájemné zarovnání použijte obrázek pozadí a přední vrstvu se stejným poměrem stran. Program vrstvy skládá z vybraných obrázků. Odlesky, vlnky a stíny musí obsahovat použité vrstvy.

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
