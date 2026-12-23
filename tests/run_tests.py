"""End-to-end tests against real VOD models, an in-memory database and real vod2mlib folders.

Needs checkouts of Dispatcharr and VOD2MLIB, and `pip install django celery django-celery-beat`:

    DISPATCHARR_SRC=../Dispatcharr VOD2MLIB_SRC=../VOD2MLIB python tests/run_tests.py

Linux only: it uses the same file locks as the Dispatcharr container.
"""
import os, sys, logging, shutil, json, time, tempfile, importlib.util
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "stubs"), os.path.dirname(HERE)]
os.environ["DISPATCHARR_SRC"] = os.path.abspath(os.environ.get("DISPATCHARR_SRC", ".deps/Dispatcharr"))
import django
from django.conf import settings
settings.configure(DATABASES={"default":{"ENGINE":"django.db.backends.sqlite3","NAME":":memory:"}},
    INSTALLED_APPS=["django.contrib.contenttypes","apps.m3u","apps.vod","apps.plugins","django_celery_beat"], USE_TZ=True, TIME_ZONE="UTC")
django.setup()
from django.core.management import call_command
call_command("migrate", run_syncdb=True, verbosity=0)
from django.db import connection
from apps.vod.models import *; from apps.m3u.models import M3UAccount; from apps.plugins.models import PluginConfig
from vod_prunarr import plugin as P
_spec = importlib.util.spec_from_file_location(
    "vod2mlib_plugin", os.path.join(os.environ.get("VOD2MLIB_SRC", ".deps/VOD2MLIB"), "plugin.py"))
_module = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(_module); V2 = _module.Plugin
logging.basicConfig(level=logging.CRITICAL); log = logging.getLogger("t")
base=tempfile.mkdtemp(prefix="vod-prunarr-test-")
mr,sr,data=f"{base}/vod/movies",f"{base}/vod/tvshows",f"{base}/data"
for d in (mr,sr,data,f"{base}/outside"): os.makedirs(d)
acc=M3UAccount.objects.create(name="p")
n=[0]
def movie(name,**kw):
    n[0]+=1; m=Movie.objects.create(name=name,**kw); M3UMovieRelation.objects.create(m3u_account=acc,movie=m,stream_id=str(n[0])); return m
def series(name,eps,**kw):
    n[0]+=1; s=Series.objects.create(name=name,**kw); rel=M3USeriesRelation.objects.create(m3u_account=acc,series=s,external_series_id=str(n[0]))
    for i in range(1,eps+1):
        n[0]+=1; e=Episode.objects.create(series=s,name=f"Ep {i}",season_number=1,episode_number=i)
        M3UEpisodeRelation.objects.create(m3u_account=acc,episode=e,series_relation=rel,stream_id=str(n[0]))
    return s
dark=series("EN - Dark Shadows (1966)",3); big=series("Big Show",8,year=2001,tmdb_id="7"); simp=series("The Simpsons",9)
small=series("Small Show",2); ncis=series("NCIS",9)
dup_big=series("Twin",6,tmdb_id="100",language="en"); dup_small=series("Twin",2,tmdb_id="100",language="fr")
old=movie("Old Film",year=1950); new=movie("New Film",year=2020,rating="8"); low=movie("Bad Film",year=2020,rating="2.0",genre="Horror, Drama")
v=V2()
def generate():
    for r in M3UMovieRelation.objects.select_related("movie"):
        folder,strm,_,_=v._movie_target_paths(r.movie,mr)
        os.makedirs(folder,exist_ok=True); open(f"{folder}/{strm}","w").write(v._build_proxy_url("http://x:9191","movie",r.movie.uuid,r.stream_id))
        open(f"{folder}/{strm[:-5]}.nfo","w").write("n")
    for r in M3USeriesRelation.objects.select_related("series","m3u_account","category"):
        v._process_single_series(r,"http://x:9191",True,sr,log,True,fetch_episodes=False)
generate()
def ls(root): return sorted(os.listdir(root))
print("generated", ls(mr), ls(sr))
S={"series_exclude_name_patterns":"Dark Shadows","max_episodes_per_series":5,"series_never_prune":"The Simpsons\nNCIS","movies_min_year":1960,
   "movies_min_rating":3,"movies_root":mr,"series_root":sr}
def run(action,**over): return P.Plugin().run(action,{}, {"settings":{**S,**over},"data_dir":data,"logger":log})
results=[]
def check(c,msg): results.append(bool(c)); print(("ok  " if c else "FAIL"),msg)
check(run("apply",dry_run_default=False)["status"]=="error","apply refused without preview")
r=run("preview"); print("\n".join(r["report"]))
check(Movie.objects.count()==3 and Series.objects.count()==7,"preview changes nothing")
check("Nothing changed" in run("apply")["message"] and Series.objects.count()==7,"dry run default")
check(run("apply",dry_run_default=False,movies_min_year=1999)["status"]=="error","rule change invalidates preview")
# Scheduled runs depend on the time of day. Pretend each one starts at the next 12:30 AM New York time,
# so the tests give the same result whenever they run.
from datetime import datetime as _DT, timedelta as _TD
from zoneinfo import ZoneInfo as _ZI
_real_cutoff_time=P._cutoff_time
_real_assigned=P._assigned_data_dir; P._assigned_data_dir=lambda cfg: data
def _cutoff_from_1230(settings, now=None, refresh=False):
    if now is None:
        now=_DT.now(_ZI("America/New_York")).replace(hour=0,minute=30,second=0,microsecond=0)+_TD(days=1)
    return _real_cutoff_time(settings, now, refresh)
P._cutoff_time=_cutoff_from_1230
check(P._scheduled_prune is not None,"task fn")
x=movie("Ancient",year=1901)
check(run("apply",dry_run_default=False)["status"]=="error","refused when unpreviewed title appears")
x.delete()
# symlink escape and a kept user video
os.symlink(f"{base}/outside", f"{sr}/Evil"); open(f"{base}/outside/a.strm","w").write(f"http://x/proxy/vod/movie/{old.uuid}")
run("preview"); res=run("apply",dry_run_default=False); print(res["message"])
check(ls(mr)==["New Film (2020)"],f"movies left {ls(mr)}")
check(ls(sr)==["Evil","NCIS","Small Show","The Simpsons","Twin"],f"series left {ls(sr)}")
check(os.path.exists(f"{base}/outside/a.strm"),"symlink target untouched")
check(len(os.listdir(f"{sr}/Twin/Season 01"))==4,f"shared folder keeps kept row's 2 eps: {os.listdir(f'{sr}/Twin/Season 01')}")
check(sorted(Series.objects.values_list("name",flat=True))==["NCIS","Small Show","The Simpsons","Twin"] and Movie.objects.count()==1,"db")
tr=f"{base}/vod/.vod-prunarr-trash"; print("trash", [p[len(tr):] for p,_,f in os.walk(tr) if f][:8])
# re-added by a provider refresh, without episodes yet
series("Big Show",0,year=2001,tmdb_id="7")
r=run("preview"); check(r["titles"]==1,f"re-added oversize series caught with 0 episodes: {r['titles']}")
res=run("apply",dry_run_default=False); check(res["status"]=="ok" and Series.objects.count()==4,res["message"])
r=run("preview"); check(r["titles"]==0,"idempotent")
# scheduled
key="vod_prunarr"; c=PluginConfig.objects.create(key=key,settings={**S,"dry_run_default":False})
series("Dark Shadows again",0)
check(P._scheduled_prune()["status"]=="ok" and Series.objects.count()==4,"scheduled removes after manual apply")
c.settings={**c.settings,"max_episodes_per_series":1}; c.save()
check(P._scheduled_prune()["status"]=="error" and Series.objects.count()==4,"scheduled blocked after rule change")
for a in ("apply_schedule","schedule_status","remove_schedule"): print(run(a)["message"])
# preview reports stubs; failed stub moves leave the database alone
c.delete(); S["movies_exclude_name_patterns"]="Dark Shadows"; m=movie("Dark Shadows film",year=2020); generate()
r=run("preview"); print([l for l in r["report"] if "folders, plus" in l])
before=Movie.objects.count()
orig=P.shutil.move; P.shutil.move=lambda *a: (_ for _ in ()).throw(PermissionError("nope"))
res=run("apply",dry_run_default=False); P.shutil.move=orig
check(res["status"]=="partial" and Movie.objects.count()==before,"stub failure keeps rows: "+res["message"])
# per-type rules
def m(kind,name,year=None,genre=None,**o): return P.Rules(o).match(kind,name,year,None,genre,0)
check(m("series","Dark Shadows",series_exclude_name_patterns="Dark Shadows")[0]==["name"],"tv rule hits tv")
check(m("movie","Dark Shadows",series_exclude_name_patterns="Dark Shadows")[0]==[],"tv rule skips movie")
check(m("series","Dark Shadows",1966,series_exclude_name_patterns="Dark Shadows (1966)")[0]==["name"],"year picks remake")
check(m("series","Dark Shadows",1991,series_exclude_name_patterns="Dark Shadows (1966)")[0]==[],"other remake kept")
check(m("movie","X",movies_exclude_name_patterns="X",series_never_prune="X")[2] is False,"never prune is per type")
check(m("series","X",1980,movies_min_year=1990)[0]==[],"year is per type")
check(m("movie","X",genre="Horror",series_exclude_genres="Horror")[0]==[],"genre is per type")
# ---- 1.3: jellyfin, csv, comparison, check, brake
import threading, csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
MODE={"fail":False,"redirect":False}; seen=[]
class H(BaseHTTPRequestHandler):
    def log_message(s,*a): pass
    def do_GET(s):
        u=urlparse(s.path); q=parse_qs(u.query); seen.append((s.path,s.headers.get("Authorization")))
        if MODE["fail"]: s.send_response(500); s.end_headers(); return
        if MODE["redirect"]: s.send_response(302); s.send_header("Location","http://127.0.0.1:1/"); s.end_headers(); return
        if u.path=="/Users": body=[{"Id":"u1"}]
        elif "ids" in q: body={"Items":[{"Type":"Series","Name":"Totally Different","ProviderIds":{"Tmdb":"555"},"Path":"/m/tv/Path Show (2001)"}]}
        elif q.get("filters")==["IsPlayed"]: body={"Items":[{"Type":"Episode","SeriesId":"s1"},{"Type":"Movie","Name":"Watched Film","Path":"/m/movies/Watched Film (1950)/x.strm"}]}
        else: body={"Items":[]}
        s.send_response(200); s.end_headers(); s.wfile.write(json.dumps(body).encode())
srv=ThreadingHTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
Movie.objects.all().delete(); Series.objects.all().delete(); shutil.rmtree(data); os.makedirs(data)
by_id=series("Renamed By Provider",8,tmdb_id="555"); by_path=series("EN - Path Show",8); gone=series("Unwatched",8); eq=series("=HYPERLINK(1)",8)
movie("Watched Film",year=1950); movie("Unseen Film",year=1950)
S={"max_episodes_per_series":5,"movies_min_year":1960,"movies_root":mr,"series_root":sr,"dry_run_default":False,
   "jellyfin_protect":True,"jellyfin_url":f"http://127.0.0.1:{srv.server_port}","jellyfin_api_key":"SECRET123"}
r=run("preview"); rep="\n".join(r["report"])
check(r["titles"]==3,f"watched kept, others listed: {r['titles']}")
check("over  100:" in rep and "over    5:     2 series" in rep,"limit comparison excludes watched")
check("SECRET123" not in rep and "SECRET123" not in json.dumps(r),"key not in output")
check(seen[0][1]=='MediaBrowser Token="SECRET123"',"auth header")
f=f"{base}/vod/vod-prunarr-reports/preview.csv"; rows=list(csv.reader(open(f,encoding="utf-8-sig")))
check(len(rows)==7 and any(x[2]=="'=HYPERLINK(1)" for x in rows),f"csv rows {len(rows)}, formula neutralised")
m_=run("check",check_title="film")["message"]; print(m_)
check("Watched Film" in m_ and "KEEP (watched" in m_ and "REMOVE (minimum year)" in m_,"check a title")
check(run("check",check_title="")["status"]=="error","check needs text")
MODE["fail"]=True
check(run("apply")["status"]=="error" and Series.objects.count()==4,"jellyfin down: nothing removed")
MODE["fail"]=False; MODE["redirect"]=True
check(run("preview")["status"]=="error","redirect refused")
MODE["redirect"]=False
run("preview"); res=run("apply"); check(res["status"]=="ok" and Series.objects.count()==2 and Movie.objects.count()==1,res["message"])
PluginConfig.objects.all().delete(); c=PluginConfig.objects.create(key="vod_prunarr",settings=S)
for i in range(60): series(f"Flood {i}",6)
out=P._scheduled_prune(); check(out["status"]=="error" and "Safety brake" in out["message"],"brake trips")
c.settings={**S,"safety_margin_percent":0}; c.save()
check(P._scheduled_prune()["status"]=="ok" and Series.objects.count()==2,"brake off allows")
# ---- 1.4: category / language filters, notifications
from apps.vod.models import VODCategory, M3USeriesRelation, M3UMovieRelation
import apps.m3u.models as m3u
srv.shutdown()
Movie.objects.all().delete(); Series.objects.all().delete(); shutil.rmtree(data); os.makedirs(data)
mod=P
mod.NOTIFY_DIR=nd=f"{base}/newsflash"
soap=VODCategory.objects.create(name="Soaps",category_type="series"); keep=VODCategory.objects.create(name="Drama",category_type="series")
def rel(obj,cat,n): M3USeriesRelation.objects.create(m3u_account=acc,series=obj,category=cat,external_series_id=str(n))
only=series("Only Soap",2); both=series("Soap And Drama",2); nocat=series("No Category",2); fr=series("French One",2,language="fr"); never=series("Kept Soap",2)
M3USeriesRelation.objects.filter(series__in=[only,both,never]).delete()
rel(only,soap,9001); rel(both,soap,9002); rel(both,keep,9003); rel(never,soap,9004)
S={"series_exclude_categories":"soap","series_exclude_languages":"FR, de","series_never_prune":"Kept Soap","movies_root":mr,"series_root":sr,"dry_run_default":False,"notify_mode":"all"}
r=run("preview"); rep="\n".join(r["report"])
check(r["titles"]==2,f"only-soap and french: {r['titles']}")
check("fr 1" in rep and "untagged 4" in rep,"language counts")
cats=list(csv.reader(open(f"{base}/vod/vod-prunarr-reports/categories.csv",encoding="utf-8-sig")))
check(["series","Soaps","3","yes"] in cats and ["series","Drama","1",""] in cats,f"categories.csv {cats}")
m_=run("check",check_title="soap")["message"]; print(m_)
check("in: Drama, Soaps" in m_ and "REMOVE (category)" in m_,"check shows categories")
spool=lambda: [json.load(open(f"{nd}/spool/{n}")) for n in sorted(os.listdir(f"{nd}/spool"))] if os.path.isdir(f"{nd}/spool") else []
check(spool()==[],"preview sends nothing")
res=run("apply"); ev=spool()
check(res["status"]=="ok" and sorted(x.name for x in Series.objects.all())==["Kept Soap","No Category","Soap And Drama"],"applied")
check(len(ev)==1 and ev[0]["source"]=="vod_prunarr" and "Only Soap" in ev[0]["body"],"summary queued")
run("apply"); check(spool()[-1]["severity"]=="warning","refusal notified")
sent=len(spool()); PluginConfig.objects.all().delete(); PluginConfig.objects.create(key="vod_prunarr",settings={**S,"notify_mode":"scheduled"})
P._scheduled_prune(); check(len(spool())==sent,"quiet night sends nothing")
series("New French",2,language="fr"); P._scheduled_prune(); check(len(spool())==sent+1,"scheduled summary")
S["notify_mode"]="off"; run("apply"); check(len(spool())==sent+1,"off sends nothing")
# ---- 1.5: fast stub search, progress
Movie.objects.all().delete(); Series.objects.all().delete(); VODCategory.objects.all().delete(); shutil.rmtree(f"{base}/vod"); os.makedirs(mr); os.makedirs(sr); shutil.rmtree(data); os.makedirs(data)
names=["EN - Amélie: The Story 4K (2001)","Wicked: For Good - 2025","AC/DC Live?","Blade Runner 2049","Keep Me (1999)","1984"]
for x in names: movie(x, **({"year":2017} if "2049" in x else {}))
s1=series("FR| Big: Show (2010)",7,tmdb_id="42"); s2=series("Little",2)
V2().run("rescan_all",{}, {"settings":{"root_folder":mr,"series_root_folder":sr,"dispatcharr_url":"http://x:1","append_tmdb_id":True,"generate_nfo":True},"logger":log}) if False else None
pv=V2()
for m in Movie.objects.all():
    fo,fn,_,_=pv._movie_target_paths(m,mr,"Cat: A",True,True); os.makedirs(fo,exist_ok=True); open(f"{fo}/{fn}","w").write(f"http://x/proxy/vod/movie/{m.uuid}?stream_id=1")
for so in Series.objects.all():
    fo,_,_=pv._series_target_folder(so,sr,"",False,True); os.makedirs(f"{fo}/Season 01",exist_ok=True)
    for e in Episode.objects.filter(series=so): open(f"{fo}/Season 01/E{e.episode_number}.strm","w").write(f"http://x/proxy/vod/episode/{e.uuid}?stream_id=1")
VODCategory.objects.create(name="Cat: A",category_type="movie")
S={"movies_exclude_name_patterns":"Am\nWicked\nAC/DC\nBlade\n1984","max_episodes_per_series":5,"movies_root":mr,"series_root":sr,"dry_run_default":False}
reads=[]; orig=P._stub_uuid; P._stub_uuid=lambda p:(reads.append(p),orig(p))[1]
events=[]
r=P.Plugin().run("preview",{}, {"settings":S,"data_dir":data,"logger":log,"report_progress":lambda pc,m=None:events.append((pc,m))})
rep="\n".join(r["report"]); print(rep[rep.index("Stub folders"):])
check(reads==[] and "5 folders match; 0 of 5" in rep and "1 folders match; 0 of 1" in rep,"preview opens no files, finds all folders")
check(events and events[0][0]<events[-1][0],"progress reported")
res=run("apply"); left=sorted(os.path.relpath(os.path.join(a,f),base) for a,_,fs in os.walk(f"{base}/vod") for f in fs if f.endswith(".strm") and "trash" not in a)
check(res["status"]=="ok" and len(left)==3,f"{res['message']} left={left}")
check(not any("Keep Me" in p_ or "Little" in p_ for p_ in reads),"kept titles never opened")
st=run("status")["message"]; print(st); check("took" in st and "Reading movie stub files" in st,"progress action")
check("Time per step" in open(f"{base}/vod/vod-prunarr-reports/vod_prunarr.log").read(),"log file")
with P._run_lock(data):
    check("is running" in run("status")["message"],"status while locked")
movie("Full Mode",year=2000); P._stub_uuid=orig
odd=f"{mr}/renamed by hand"; os.makedirs(odd); m=Movie.objects.get(name="Full Mode"); open(f"{odd}/a.strm","w").write(f"http://x/proxy/vod/movie/{m.uuid}?stream_id=1")
S["movies_exclude_name_patterns"]="Full Mode"; S["stub_search"]="full"; run("preview"); run("apply"); check(not os.path.exists(odd),"full mode finds renamed folder")
# ---- 1.6: leftovers, stop, cutoff
from datetime import datetime as DT
from zoneinfo import ZoneInfo
def fresh():
    for m_ in (Movie,Series): m_.objects.all().delete()
    for d_ in (f"{base}/vod",data): shutil.rmtree(d_,ignore_errors=True)
    for d_ in (mr,sr,data): os.makedirs(d_)
def stub(m,folder):
    os.makedirs(f"{mr}/{folder}",exist_ok=True); open(f"{mr}/{folder}/x.strm","w").write(f"http://x/proxy/vod/movie/{m.uuid}?stream_id=1")
fresh(); S={"movies_exclude_name_patterns":"Gone","movies_root":mr,"series_root":sr,"dry_run_default":False}
g=movie("Gone One",year=2001); k=movie("Stay",year=2002); stub(g,"odd name"); stub(k,"Stay (2002)")
run("preview"); run("apply"); check(os.path.exists(f"{mr}/odd name") and Movie.objects.count()==1,"odd folder left by fast")
r=run("preview"); check("1 earlier removals" in "\n".join(r["report"]),"preview mentions leftovers")
S["stub_search"]="full"; run("preview"); res=run("apply")
check(not os.path.exists(f"{mr}/odd name") and os.path.exists(f"{mr}/Stay (2002)"),f"full clears leftover later: {res['message']}")
S["stub_search"]="fast"; stub(g,"Gone One (2001)"); run("preview"); run("apply"); check(not os.path.exists(f"{mr}/Gone One (2001)"),"fast clears regenerated leftover")
# a remembered id that is live again is never touched
back=Movie.objects.create(name="Stay Back",year=2003,uuid=g.uuid); stub(back,"Gone One (2001)"); run("preview"); run("apply")
check(os.path.exists(f"{mr}/Gone One (2001)"),"live id protected")
n0=len(os.listdir(f"{base}/vod/.vod-prunarr-trash")); run("preview"); run("apply"); check(len(os.listdir(f"{base}/vod/.vod-prunarr-trash"))==n0,"no empty trash folders")
# stop
check(run("stop")["message"]=="Nothing is running.","stop when idle")
fresh(); ms=[movie(f"Gone {i}",year=2000) for i in range(30)]
for m_ in ms: stub(m_,f"{m_.name} (2000)")
run("preview"); og=P._retire; cnt=[0]; ot=P.monitor.Progress.step
def slow(*a,**kw):
    cnt[0]+=1
    if cnt[0]==10: check("Stopping" in run("stop")["message"],"stop accepted")
    return og(*a,**kw)
P._retire=slow
def step(self,*a,**kw): self._guarded=0; return ot(self,*a,**kw)
P.monitor.Progress.step=step
res=run("apply"); P._retire=og
check(res["status"]=="partial" and "retired 10" in res["message"] and Movie.objects.count()==30,res["message"])
check("Stop button" in run("status")["message"],"status shows stop")
check(run("apply")["status"]=="error","needs new preview after stop")
run("preview"); res=run("apply"); check(res["status"]=="ok" and Movie.objects.count()==0 and "retired 20" in res["message"],res["message"])
# stop in preview
movie("Gone X"); oe=P._evaluate
P._evaluate=lambda *a,**kw:(run("stop"),oe(*a,**kw))[1]
res=run("preview"); P._evaluate=oe; check(res["status"]=="error" and "Stop button" in res["message"],"preview stops")
# cutoff
Z=ZoneInfo("America/New_York"); C={"schedule_cutoff":"00:55","schedule_timezone":"America/New_York"}
check(P._cutoff_time(C,DT(2026,12,23,0,30,tzinfo=Z))==DT(2026,12,23,0,55,tzinfo=Z).timestamp(),"cutoff same night")
check(P._cutoff_time(C,DT(2026,12,22,23,0,tzinfo=Z))==DT(2026,12,23,0,55,tzinfo=Z).timestamp(),"cutoff over midnight")
try: P._cutoff_time(C,DT(2026,12,23,1,5,tzinfo=Z)); check(False,"late start")
except P.Stopped: check(True,"late start skipped")
check(P._cutoff_time({"schedule_cutoff":""}) is None,"blank = none")
check(run("apply_schedule",schedule_cutoff="nope")["status"]=="error","bad cutoff rejected")
check("WARNING" in run("apply_schedule",schedule_cron="0 3 * * *",schedule_cutoff="00:55")["message"],"late cron warned")
check("WARNING" not in run("apply_schedule",schedule_cutoff="00:55")["message"],"default cron fine")
S["schedule_cutoff"]=""; run("preview"); run("apply"); movie("Gone Y")
PluginConfig.objects.all().delete(); PluginConfig.objects.create(key="vod_prunarr",settings={**S,"schedule_cutoff":"00:55"})
oc=P._cutoff_time; P._cutoff_time=lambda *a,**k:time.time()-1; res=P._scheduled_prune(); P._cutoff_time=oc
check(res["status"]=="error" and Movie.objects.count()==1,f"scheduled cutoff: {res['message']}")
# ---- 1.7: ombi
OM={"code":200,"movie":[{"title":"Asked Film","theMovieDbId":77,"approved":True,"releaseDate":"1970-05-01T00:00:00"},
  {"title":"Pending Film","theMovieDbId":78,"approved":False,"releaseDate":"1970-01-01T00:00:00"},
  {"title":"Denied Film","approved":True,"denied":True,"releaseDate":"1970-01-01T00:00:00"},
  {"title":"Four K","approved":False,"approved4K":True,"releaseDate":"1971-01-01T00:00:00"},
  {"title":"Remake","approved":True,"theMovieDbId":0,"releaseDate":"2015-01-01T00:00:00"}],
 "tv":[{"title":"Asked Soap","externalProviderId":5,"releaseDate":"1975-01-01T00:00:00","childRequests":[{"approved":False},{"approved":True}]},
  {"title":"Pending Show","releaseDate":"1975-01-01T00:00:00","childRequests":[{"approved":False}]}]}
oh=[]
class O(BaseHTTPRequestHandler):
    def log_message(s,*a): pass
    def do_GET(s):
        oh.append((s.command,s.path,s.headers.get("ApiKey")))
        s.send_response(OM["code"]); s.end_headers()
        s.wfile.write(OM["raw"] if "raw" in OM else json.dumps(OM["movie" if s.path.endswith("/movie") else "tv"]).encode())
os_=ThreadingHTTPServer(("127.0.0.1",0),O); threading.Thread(target=os_.serve_forever,daemon=True).start()
fresh()
movie("Other Name",year=1970,tmdb_id="77"); movie("Pending Film",year=1970); movie("Denied Film",year=1970); movie("EN - Four K (1971)",year=1972); movie("Remake",year=1960)
series("Asked Soap",9,year=1975); series("Pending Show",2,year=1975)
S={"movies_min_year":1985,"series_min_year":1985,"series_exclude_name_patterns":"Asked Soap","movies_root":mr,"series_root":sr,"dry_run_default":False,
   "ombi_protect":True,"ombi_url":f"http://127.0.0.1:{os_.server_port}/","ombi_api_key":"OMBISECRET"}
r=run("preview"); rep="\n".join(r["report"]); print(rep[rep.index("Ombi prot"):][:120])
check(r["titles"]==4 and "1 approved shows and 3 approved movies; 3 titles" in rep,f"ombi keeps approved only: {r['titles']}")
check("OMBISECRET" not in json.dumps(r) and "OMBISECRET" not in open(f"{base}/vod/vod-prunarr-reports/vod_prunarr.log").read(),"ombi key not leaked")
check(all(h[0]=="GET" and h[2]=="OMBISECRET" for h in oh),"ombi header, GET only")
check("approved in Ombi" in run("check",check_title="Asked")["message"],"check shows ombi")
for bad in ({"code":401},{"raw":b"<html>"},{"raw":b"{}"}):
    keep_=dict(OM); OM.update(bad); res=run("apply"); OM.clear(); OM.update(keep_)
    check(res["status"]=="error" and Movie.objects.count()==5 and "OMBISECRET" not in res["message"],f"fails closed: {res['message'][:110]}")
run("preview"); res=run("apply"); check(sorted(m.name for m in Movie.objects.all())==["EN - Four K (1971)","Other Name"] and Series.objects.get().name=="Asked Soap",res["message"])
# ---- 1.8: rating keep, refresh trigger
import core.utils as CU
fresh(); PluginConfig.objects.all().delete()
movie("Classic",year=1972,rating="8.7"); movie("Dud",year=1972,rating="4.1"); movie("Unrated",year=1972); movie("Named",year=1990,rating="9")
series("Great Long",9,rating="8.5"); series("Soapy",2,rating="8.9"); series("Long",9,rating="6")
S={"movies_min_year":1980,"movies_keep_min_rating":7,"movies_exclude_name_patterns":"Named","max_episodes_per_series":5,"series_keep_min_rating":8,"series_exclude_name_patterns":"Soapy",
   "movies_root":mr,"series_root":sr,"dry_run_default":False,"schedule_cutoff":"","run_after_refresh":True}
r=run("preview"); rep="\n".join(r["report"])
check(r["titles"]==5 and "high rating 2" in rep and "Classic (1972) <- rated 8.7" in rep,f"rating keeps, name rule wins: {r['titles']}")
check("over    5:     1 series" in rep,"comparison skips well rated")
m_=run("check",check_title="Classic")["message"]; check("KEEP (rated 8.7" in m_,m_)
check("keep: high rating" in open(f"{base}/vod/vod-prunarr-reports/preview.csv",encoding="utf-8-sig").read(),"csv shows rating")
P.VOD_POLL=0.02; P.VOD_START_WAIT=0.3; P.BUSY_WAIT=0.1
cfg=PluginConfig.objects.create(key="vod_prunarr",settings=S)
def ev(**over): return P.Plugin().run("after_refresh",{"event":"m3u_refresh","payload":{}},{"settings":{**S,**over},"data_dir":data,"logger":log})
check("Skipped" in ev()["message"] and Movie.objects.count()==4,"event needs manual apply first")
run("preview"); run("apply"); check(Movie.objects.count()==1 and Series.objects.count()==1,"applied")
check("Off" in ev(run_after_refresh=False)["message"] and "by itself" in run("after_refresh")["message"],"off and button do nothing")
# load starts late, brings a title back near the end
order=[]
def load():
    time.sleep(0.1); CU.LOCKS.add(("refresh_vod_content",acc.id)); time.sleep(0.3); order.append("loaded"); CU.LOCKS.clear()
ot_=P._evaluate; P._evaluate=lambda *a,**k:(order.append("evaluated"),ot_(*a,**k))[1]
movie("Dud",year=1972,rating="4.1"); th=threading.Thread(target=load); th.start(); res=ev(); th.join()
check(order==["loaded","evaluated"] and Movie.objects.count()==1,f"waits for load: {order} {res['message']}")
P._evaluate=ot_
movie("Dud",year=1972,rating="4.1"); ev(); check(Movie.objects.count()==1,"runs if no load seen")
with P._run_lock(data,"refresh.lock"): check("already waiting" in ev()["message"],"one waiter")
cfg.settings={**S,"movies_min_year":1990}; cfg.save(); movie("Dud",year=1972,rating="4.1"); res=ev(); check(res["status"]=="error" and Movie.objects.count()==2,f"changed rules blocked: {res['message']}")
cfg.settings=S; cfg.save()
for i in range(60): movie(f"Flood {i}",year=1970,rating="3")
check("Safety brake" in ev()["message"] and Movie.objects.count()==62,"brake on refresh")
Movie.objects.filter(name__startswith="Flood").delete()
def hold():
    with P._run_lock(data): time.sleep(2.6)
th=threading.Thread(target=hold); th.start(); time.sleep(0.1); res=ev(); th.join(); check(res["status"]=="ok" and Movie.objects.count()==1,f"retries while busy: {res['message']}")
for h_,ok_ in ((0,True),(1,False),(3,False),(6,True),(15,True)):
    try: P._cutoff_time(C,DT(2026,12,23,h_,30,tzinfo=Z),refresh=True); got=True
    except P.Stopped: got=False
    check(got==ok_,f"refresh at {h_}:30 allowed={got}")
# ---- 1.8.1: brake counts only new titles; memory does not grow
fresh(); S={"movies_exclude_name_patterns":"Flood","movies_root":mr,"series_root":sr,"dry_run_default":False,"schedule_cutoff":"","run_after_refresh":True}
cfg.settings=S; cfg.save()
def flood(a,b):
    for i in range(a,b): movie(f"Flood {i}",year=2000)
flood(0,300); run("preview"); run("apply"); check(Movie.objects.count()==0,"300 removed by hand")
S["movies_min_year"]=1950; cfg.settings=S; cfg.save(); run("preview"); run("apply")  # rules change, nothing to remove
flood(0,300); res=ev(); check(res["status"]=="ok" and Movie.objects.count()==0,f"re-added titles are not blocked: {res['message']}")
flood(0,300); ev(); flood(0,300); ev(); rt=json.load(open(f"{data}/retired.json")); check(len(rt)==300 and max(len(e["uuids"]) for e in rt)<=5,f"memory stays at {len(rt)} titles")
flood(0,300); flood(300,374); res=ev(); check(res["status"]=="ok","74 new allowed (25% of 300)")
flood(400,520); res=ev(); check("Safety brake" in res["message"] and Movie.objects.count()==120,res["message"])
# ---- 1.8.3: private data stays in the assigned folder; an earlier install's data is copied once
from types import SimpleNamespace as NS
root=f"{base}/_data"; zipd,dird=f"{root}/vod_prunarr",f"{root}/vod-prunarr"
def put(path,text): os.makedirs(os.path.dirname(path),exist_ok=True); open(path,"w").write(text)
def tree(d): return {os.path.relpath(os.path.join(r,f),d):open(os.path.join(r,f)).read() for r,_,fs in os.walk(d) for f in fs}
def reset(): shutil.rmtree(root,ignore_errors=True); os.makedirs(dird)
reset(); P._copy_earlier_data(dird,log); check(tree(dird)=={},"fresh install: nothing to copy")
put(f"{zipd}/state.json",'{"a":1}'); put(f"{zipd}/retired.json","[]"); put(f"{zipd}/runs/removed-1.json","[1]"); put(f"{zipd}/run.lock","")
before=tree(zipd); P._copy_earlier_data(dird,log)
check(tree(dird)=={"state.json":'{"a":1}',"retired.json":"[]","runs/removed-1.json":"[1]"},"earlier data copied, lock left out")
check(tree(zipd)==before,"earlier folder unchanged")
put(f"{zipd}/state.json",'{"a":2}'); P._copy_earlier_data(dird,log); check(tree(dird)["state.json"]=='{"a":1}',"copied only once")
put(f"{dird}/run.lock",""); os.remove(f"{dird}/state.json"); P._copy_earlier_data(dird,log); check(not os.path.exists(f"{dird}/state.json"),"a reset is not undone")
reset(); put(f"{zipd}/state.json","{}"); real=os.replace
def fail(a,b): raise OSError("disk full")
os.replace=fail
try: P._copy_earlier_data(dird,log); check(False,"failed copy stops the run")
except P.PrunarrError: check(True,"failed copy stops the run")
finally: os.replace=real
P._copy_earlier_data(dird,log); check("state.json" in tree(dird),"failed copy is tried again")
P._copy_earlier_data(data,log); check(True,"other folder names ignored")
here=os.path.dirname(os.path.dirname(os.path.abspath(P.__file__)))
check(_real_assigned(NS(slug="vod-prunarr",key="vod_prunarr"))==f"{here}/_data/vod-prunarr","slug names the folder")
check(_real_assigned(NS(slug="",key="vod_prunarr"))==f"{here}/_data/vod_prunarr","key names the folder without a slug")
import ast
_src=open(os.path.join(os.environ["DISPATCHARR_SRC"],"apps/plugins/sandbox.py")).read(); _ns={"os":os}
exec(compile(ast.Module([n_ for n_ in ast.parse(_src).body if getattr(n_,"name","")=="stable_plugin_data_path"],[]),"sandbox.py","exec"),_ns)
stable_plugin_data_path=_ns["stable_plugin_data_path"]
check(_real_assigned(NS(slug="vod-prunarr",key="vod_prunarr"))==stable_plugin_data_path("vod_prunarr",os.path.dirname(P.__file__),"vod-prunarr"),"same folder as Dispatcharr's own rule")
# A whole switch: ZIP install approves its rules, then the plugin runs from the directory folder.
fresh(); reset(); movie("Flood 1"); S2={**S,"schedule_cutoff":""}
def at(d,action): return P.Plugin().run(action,{},{"settings":S2,"data_dir":d,"logger":log})
at(zipd,"preview"); check(at(zipd,"apply")["status"]=="ok" and Movie.objects.count()==0,"ZIP install applied")
kept=tree(zipd); movie("Flood 1"); PluginConfig.objects.all().delete(); PluginConfig.objects.create(key="vod_prunarr",slug="vod-prunarr",enabled=True,settings=S2)
P._assigned_data_dir=lambda cfg: dird; time.sleep(1.1)  # records are named by the second
res=P.scheduled_prune(data_dir=zipd); check(res["status"]=="ok" and Movie.objects.count()==0,f"old schedule still runs: {res['message']}")
check(tree(zipd)==kept,"nothing written to the old folder"); check(len([f for f in tree(dird) if f.startswith("runs/")])==2,"new record in the assigned folder")

shutil.rmtree(base,ignore_errors=True)
print(f"{sum(results)} of {len(results)} checks passed")
sys.exit(0 if results and all(results) else 1)
