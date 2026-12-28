"""Conservative EK-1 form role/count evidence, never eligibility-grade."""
import re
import unicodedata

VERSION = 1
def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKD", str(s).replace("ı","i").replace("İ","I").replace("¢","c").lower()) if not unicodedata.combining(c))
HEADER = re.compile(r"kurum\s+disi\s+kamu\s+i[s][cg][il]\s+alimi\s+(?:i|\[)lan\s+formu")
def header(text):
    s = norm(text).replace("\n"," ").replace("|"," ")
    return bool(HEADER.search(s) or (
        re.search(r"\bek\s*[-–]?\s*1\b", s)
        and re.search(r"\bkurum\s+adi", s)
        and re.search(r"\bmeslek\s+adi", s)
        and re.search(r"\b(?:a[cg]ik|asik)\s+(?:is|ls)\s+sayis", s)
        and re.search(r"\bformu\b", s)))
def structural_form(text):
    # Barcode can obscure EK-1; demand labels must all be visible, not just
    # a generic cover-letter mention of the form.
    s=norm(text)
    return all(re.search(p,s) for p in (r"\bilan\s+formu\b",r"\bkurum\s+adi",r"\bmeslek\s+adi",r"\b(?:acik|agik)\s+is\s+sayis[ it]",r"\bbasvuru\s+tarihleri",r"\bniteligi"))

def looks_ek1(text):
    h=norm("\n".join(text.splitlines()[:12]))
    return bool(structural_form(text) or re.search(r"\bekk?\s*[-–]?\s*1\b",h) or header(h) or re.search(r"kurum\s+disi\s+kamu.{0,30}alimi.{0,12}formu",h))
ROLES=("Büro Görevlisi","Büro Personeli","Uzman","Elektrik Teknikeri","Temizlik Görevlisi",
       "Temizlik Görevlisi (Yaşlı, Engelli)","Destek Personeli","Güvenlik Görevlisi",
       "Özel Güvenlik Görevlisi","Sağlık Teknikeri","Tekniker","Teknisyen","Şoför","İşçi","Aşçı","Memur","Mühendis","Hemşire","Elektrikçi","Sekreter")
def key(s): return re.sub(r"[^a-z]","",norm(s))
ROLE_MAP={key(r):r for r in ROLES}
ROLE_MAP.update(temizlikgerevlisi="Temizlik Görevlisi",soferotomobilkamyonet="Şoför",soforotomobilkamyonet="Şoför",burogorevliisi="Büro Görevlisi",temizlikgorevlisiyashengelli="Temizlik Görevlisi (Yaşlı, Engelli)")
NUM={"bir":1,"iki":2,"uc":3,"dort":4,"bes":5,"alti":6,"yedi":7,"sekiz":8,"dokuz":9,"on":10,"yirmi":20,"otuz":30,"kirk":40,"elli":50,"altmis":60,"yetmis":70,"seksen":80,"doksan":90,"yuz":100}
def number(s):
    a=s.split()
    if len(a)==1:return NUM.get(a[0])
    if len(a)==2 and NUM.get(a[0],0) in range(10,100,10) and NUM.get(a[1],0) in range(1,10):return NUM[a[0]]+NUM[a[1]]
    return None
QUOTA=re.compile(r"(?:a[cg]ik\s*i[s5]|acicls|acikls)\s*sayisi?\s*:\s*([0-9]{1,4})(?:\s*\(([a-z ]+)\))?\s*$")
def extract(page, header_confirmed=False):
    if not page.get("ok") or not header_confirmed or (page.get("mean_confidence") or 0)<55:return []
    words=[w for w in page.get("words",[]) if w.get("text") and w.get("conf",-1)>=0]
    def cy(w):return (w["bbox"][1]+w["bbox"][3])/2
    hits=[]
    for w in words:
        if not re.fullmatch(r"(?:a[cg]ik|acicls|acikls)",norm(w["text"])):continue
        x=w["bbox"][0]; y=cy(w); h=w["bbox"][3]-w["bbox"][1]
        tol=max(18,min(48,h*1.4))
        right=sorted([q for q in words if q["bbox"][0]>=x and abs(cy(q)-y)<=tol],key=lambda q:q["bbox"][0])
        # Ignore low-confidence single punctuation before the count, never a sign/decimal.
        first_digit_x=min((q["bbox"][0] for q in right if re.fullmatch(r"[0-9]+",q["text"])),default=-1)
        right=[q for q in right if not (q["text"] in (",", "|", "'","‘") and q["conf"]<40 and q["bbox"][0]<first_digit_x)]
        s=norm(" ".join(q["text"] for q in right)).replace("|","").strip()
        m=QUOTA.fullmatch(s)
        if not m:continue
        n=int(m[1])
        if not 1<=n<=5000 or (m[2] and number(m[2])!=n):continue
        digits=[q for q in right if q["text"]==m[1]]
        if len(digits)!=1 or digits[0]["conf"]<65:continue
        left=[q for q in words if q["bbox"][2]<x and abs(cy(q)-y)<=tol and q["text"] not in ("|",":","‘","'")]
        # Sort first line left-to-right; wrapped parenthetical can start at far left.
        left.sort(key=lambda q:cy(q))
        groups=[]
        for q in left:
            if not groups or abs(cy(q)-cy(groups[-1][0]))>max(10,h*.55):groups.append([q])
            else:groups[-1].append(q)
        raw=norm(" ".join(" ".join(q["text"] for q in sorted(g,key=lambda q:q["bbox"][0])) for g in groups))
        explicit=bool(re.match(r"meslek\s+adi",raw))
        value=re.sub(r"^meslek\s+adi\s*:?\s*","",raw)
        if re.search(r"[0-9]",value):continue
        title=ROLE_MAP.get(key(value))
        if not title:continue
        prior=norm(" ".join(q["text"] for q in sorted(words,key=lambda q:(q["bbox"][1]//20,q["bbox"][0])) if y-5*tol<=cy(q)<y-tol))
        if not explicit and not re.search(r"talep\s*/?\s*basvuru",prior):continue
        hits.append((title,n))
    if len(hits)!=1:return []
    return [{"title":hits[0][0],"quota":hits[0][1],"method":"OCR_EK1_LAYOUT","page":page["page_number"]}]

def extract_labeled_line(page, confirmed=False):
    """Explicit same-line labels, allowlisted title and confident integer only."""
    if not page.get("ok") or not confirmed or (page.get("mean_confidence") or 0)<55:
        return []
    hits=[]
    for line in page.get("lines",[]):
        raw=norm(line.get("text","")).replace("|"," ").strip()
        m=re.fullmatch(r"meslek\s+adi\s*:\s*(.+?)\s+(?:acik|agik)\s+(?:is|ls)\s+sayis[it]\s*:\s*(\d{1,4})",raw)
        if not m or (line.get("mean_conf") or 0)<70: continue
        title=ROLE_MAP.get(key(m[1])); n=int(m[2])
        if not title or not 1<=n<=5000 or re.search(r"\d",m[1]):continue
        box=line.get("bbox") or []
        if len(box)!=4:continue
        digits=[w for w in page.get("words",[]) if w.get("text")==m[2] and w.get("conf",0)>=65 and box[0]<=w["bbox"][0]<=box[2] and box[1]<=w["bbox"][1]<=box[3]]
        if len(digits)!=1:continue
        hits.append((title,n))
    if len(hits)!=1:return []
    return [{"title":hits[0][0],"quota":hits[0][1],"method":"OCR_EK1_LAYOUT","page":page["page_number"]}]
