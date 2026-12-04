import os, sqlite3, secrets, hashlib, hmac, uuid
from datetime import datetime
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_from_directory, abort

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, 'repository.db')
UPLOADS = os.path.join(BASE, 'uploads')
os.makedirs(UPLOADS, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret-change-me')
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024
ALLOWED_EXT = {'pdf','doc','docx','txt'}
FACULTIES = ['Arts','Education','Law','Pharmacy','Science','Social Sciences','Technology','The Social Sciences']
OUTPUT_TYPES = ['Thesis','Dissertation','Journal Article','Conference Paper','Project Report','Book','Dataset']


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 120_000)
    return salt.hex() + '$' + digest.hex()


def check_password(password, stored):
    try:
        salt_hex, digest_hex = stored.split('$', 1)
        digest = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt_hex), 120_000)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


SCHEMA = """
CREATE TABLE IF NOT EXISTS role (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL,
  description TEXT
);
CREATE TABLE IF NOT EXISTS "user" (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  email TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  role_id INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(role_id) REFERENCES role(id)
);
CREATE TABLE IF NOT EXISTS faculty (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS department (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  faculty_id INTEGER NOT NULL,
  UNIQUE(name, faculty_id),
  FOREIGN KEY(faculty_id) REFERENCES faculty(id)
);
CREATE TABLE IF NOT EXISTS output_type (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS author (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS research_output (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  abstract TEXT NOT NULL,
  keywords TEXT NOT NULL,
  year INTEGER NOT NULL,
  file_name TEXT,
  access_level TEXT NOT NULL DEFAULT 'open',
  department_id INTEGER NOT NULL,
  output_type_id INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(department_id) REFERENCES department(id),
  FOREIGN KEY(output_type_id) REFERENCES output_type(id)
);
CREATE TABLE IF NOT EXISTS output_author (
  output_id INTEGER NOT NULL,
  author_id INTEGER NOT NULL,
  position INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(output_id, author_id),
  FOREIGN KEY(output_id) REFERENCES research_output(id),
  FOREIGN KEY(author_id) REFERENCES author(id)
);
CREATE TABLE IF NOT EXISTS submission (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  output_id INTEGER UNIQUE NOT NULL,
  submitted_by INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',
  moderation_note TEXT,
  submitted_at TEXT NOT NULL,
  reviewed_by INTEGER,
  reviewed_at TEXT,
  FOREIGN KEY(output_id) REFERENCES research_output(id),
  FOREIGN KEY(submitted_by) REFERENCES "user"(id),
  FOREIGN KEY(reviewed_by) REFERENCES "user"(id)
);
CREATE TABLE IF NOT EXISTS usage_statistic (
  output_id INTEGER PRIMARY KEY,
  views INTEGER NOT NULL DEFAULT 0,
  downloads INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY(output_id) REFERENCES research_output(id)
);
-- Read-only convenience view joining the normalized tables for search and display.
CREATE VIEW IF NOT EXISTS output_view AS
SELECT r.id, r.title,
       (SELECT GROUP_CONCAT(name, '; ') FROM (
           SELECT a.name FROM output_author oa JOIN author a ON a.id = oa.author_id
           WHERE oa.output_id = r.id ORDER BY oa.position)) AS authors,
       r.abstract, r.keywords,
       f.name AS faculty, d.name AS department, t.name AS output_type,
       r.year, r.file_name, r.access_level,
       s.status, s.submitted_by, s.moderation_note, u.name AS submitter,
       COALESCE(us.views, 0) AS views, COALESCE(us.downloads, 0) AS downloads,
       r.created_at
FROM research_output r
JOIN department d ON d.id = r.department_id
JOIN faculty f ON f.id = d.faculty_id
JOIN output_type t ON t.id = r.output_type_id
JOIN submission s ON s.output_id = r.id
LEFT JOIN "user" u ON u.id = s.submitted_by
LEFT JOIN usage_statistic us ON us.output_id = r.id;
"""

ROLES = [('Contributor', 'Registered user who submits research outputs'),
         ('Moderator', 'Reviews and approves or rejects submissions'),
         ('Administrator', 'Full access: moderation, statistics and user management')]


def get_or_create(conn, table, name, **extra):
    cols = ['name'] + list(extra)
    vals = [name] + list(extra.values())
    where = ' AND '.join(c + '=?' for c in cols)
    row = conn.execute('SELECT id FROM ' + table + ' WHERE ' + where, vals).fetchone()
    if row:
        return row['id']
    marks = ','.join('?' * len(cols))
    cur = conn.execute('INSERT INTO ' + table + '(' + ','.join(cols) + ') VALUES(' + marks + ')', vals)
    return cur.lastrowid


def role_id(conn, name):
    return conn.execute('SELECT id FROM role WHERE name=?', (name,)).fetchone()['id']


def split_authors(text):
    parts = [p.strip() for p in text.replace(',', ';').split(';')]
    return [p for p in parts if p]


def add_output(conn, title, authors, abstract, keywords, faculty, department, output_type,
               year, file_name, access_level, status, submitted_by):
    now = datetime.utcnow().isoformat()
    fid = get_or_create(conn, 'faculty', faculty)
    did = get_or_create(conn, 'department', department, faculty_id=fid)
    tid = get_or_create(conn, 'output_type', output_type)
    oid = conn.execute(
        'INSERT INTO research_output(title,abstract,keywords,year,file_name,access_level,'
        'department_id,output_type_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)',
        (title, abstract, keywords, year, file_name, access_level, did, tid, now)).lastrowid
    for pos, name in enumerate(split_authors(authors), 1):
        aid = get_or_create(conn, 'author', name)
        conn.execute('INSERT OR IGNORE INTO output_author(output_id,author_id,position) VALUES(?,?,?)',
                     (oid, aid, pos))
    conn.execute('INSERT INTO submission(output_id,submitted_by,status,submitted_at) VALUES(?,?,?,?)',
                 (oid, submitted_by, status, now))
    conn.execute('INSERT INTO usage_statistic(output_id) VALUES(?)', (oid,))
    return oid


def init_db():
    conn = db()
    conn.executescript(SCHEMA)
    for name, desc in ROLES:
        conn.execute('INSERT OR IGNORE INTO role(name,description) VALUES(?,?)', (name, desc))
    admin = conn.execute('SELECT id FROM "user" WHERE email=?', ('admin@ui.edu.ng',)).fetchone()
    if not admin:
        conn.execute('INSERT INTO "user"(name,email,password_hash,role_id,created_at) VALUES(?,?,?,?,?)',
                     ('Repository Administrator', 'admin@ui.edu.ng', hash_password('Admin@12345'),
                      role_id(conn, 'Administrator'), datetime.utcnow().isoformat()))
    if conn.execute('SELECT COUNT(*) c FROM research_output').fetchone()['c'] == 0:
        samples = [
          ('Machine Learning Approaches for Student Performance Prediction','Adebayo T.; Okafor N.','A study of supervised learning methods for predicting student performance.','machine learning, education, prediction','Science','Computer Science','Project Report',2025),
          ('Digital Library Services and User Experience in Nigerian Universities','Ibrahim K.; Bello A.','An assessment of digital library service use and user experience.','digital library, usability, Nigeria','Social Sciences','Library and Information Science','Journal Article',2024),
          ('Mobile Learning Adoption Among University Students','Ojo M.; Yusuf R.','Factors influencing adoption of mobile learning services among students.','mobile learning, adoption, students','Education','Educational Technology','Thesis',2025),
          ('Data Privacy Practices in Higher Education Systems','Okoro P.; Adekunle S.','A review of privacy practices for student information systems.','privacy, data protection, higher education','Technology','Computer Science','Conference Paper',2023),
          ('Open Access Repositories and Scholarly Visibility','Lawal F.; Eze C.','The role of institutional repositories in scholarly communication.','open access, repository, visibility','Arts','Communication and Language Arts','Journal Article',2024),
        ]
        for t, a, ab, k, f, d, ot, y in samples:
            add_output(conn, t, a, ab, k, f, d, ot, y, None, 'open', 'approved', None)
    conn.commit(); conn.close()


def current_user():
    uid = session.get('user_id')
    if not uid: return None
    conn = db()
    u = conn.execute('SELECT u.*, r.name AS role FROM "user" u JOIN role r ON r.id=u.role_id WHERE u.id=?', (uid,)).fetchone()
    conn.close(); return u


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user():
            flash('Please log in first.')
            return redirect(url_for('login', next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def role_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            u = current_user()
            if not u or u['role'] not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return deco


@app.context_processor
def inject_user():
    return {'current_user': current_user(), 'faculties': FACULTIES, 'output_types': OUTPUT_TYPES}

@app.route('/')
def index():
    q = request.args.get('q','').strip(); faculty=request.args.get('faculty',''); department=request.args.get('department',''); author=request.args.get('author',''); output_type=request.args.get('output_type',''); year=request.args.get('year','')
    conn=db(); where=['status="approved"']; params=[]
    if q:
        where.append('(title LIKE ? OR authors LIKE ? OR keywords LIKE ? OR abstract LIKE ?)'); params += [f'%{q}%']*4
    if faculty: where.append('faculty=?'); params.append(faculty)
    if department: where.append('department LIKE ?'); params.append(f'%{department}%')
    if author: where.append('authors LIKE ?'); params.append(f'%{author}%')
    if output_type: where.append('output_type=?'); params.append(output_type)
    if year.isdigit(): where.append('year=?'); params.append(int(year))
    sql='SELECT * FROM output_view WHERE '+' AND '.join(where)+' ORDER BY year DESC, id DESC'
    rows=conn.execute(sql,params).fetchall()
    departments=[r['department'] for r in conn.execute('SELECT DISTINCT department FROM output_view WHERE status="approved" ORDER BY department').fetchall()]
    years=[r['year'] for r in conn.execute('SELECT DISTINCT year FROM output_view WHERE status="approved" ORDER BY year DESC').fetchall()]
    conn.close(); return render_template('index.html', outputs=rows, q=q, faculty=faculty, department=department, author=author, output_type=output_type, year=year, departments=departments, years=years)

@app.route('/output/<int:oid>')
def output_detail(oid):
    conn=db(); row=conn.execute('SELECT * FROM output_view WHERE id=?',(oid,)).fetchone()
    if not row or row['status']!='approved': abort(404)
    conn.execute('UPDATE usage_statistic SET views=views+1 WHERE output_id=?',(oid,)); conn.commit(); conn.close()
    return render_template('detail.html', output=row)

@app.route('/download/<int:oid>')
def download(oid):
    conn=db(); row=conn.execute('SELECT * FROM output_view WHERE id=?',(oid,)).fetchone()
    if not row or row['status']!='approved': abort(404)
    if row['access_level']=='restricted' and not current_user():
        flash('This item is restricted. Please log in.'); return redirect(url_for('login'))
    if not row['file_name']: flash('This sample record has no attached file.'); return redirect(url_for('output_detail',oid=oid))
    conn.execute('UPDATE usage_statistic SET downloads=downloads+1 WHERE output_id=?',(oid,)); conn.commit(); conn.close()
    return send_from_directory(UPLOADS,row['file_name'],as_attachment=True)

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method=='POST':
        name=request.form['name'].strip(); email=request.form['email'].strip().lower(); password=request.form['password']
        if not (email.endswith('@ui.edu.ng') or email.endswith('@dlc.ui.edu.ng')):
            flash('Use a University of Ibadan email address ending in @ui.edu.ng or @dlc.ui.edu.ng.')
            return render_template('register.html')
        if len(password)<8: flash('Password must be at least 8 characters.'); return render_template('register.html')
        conn=db()
        try:
            cur=conn.execute('INSERT INTO "user"(name,email,password_hash,role_id,created_at) VALUES(?,?,?,?,?)',(name,email,hash_password(password),role_id(conn,'Contributor'),datetime.utcnow().isoformat())); conn.commit(); uid=cur.lastrowid
        except sqlite3.IntegrityError:
            conn.close(); flash('An account with that email already exists.'); return render_template('register.html')
        conn.close(); session['user_id']=uid; flash('Account created.'); return redirect(url_for('index'))
    return render_template('register.html')

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method=='POST':
        email=request.form['email'].strip().lower(); password=request.form['password']; conn=db(); u=conn.execute('SELECT * FROM "user" WHERE email=?',(email,)).fetchone(); conn.close()
        if u and check_password(password,u['password_hash']): session['user_id']=u['id']; return redirect(request.args.get('next') or url_for('index'))
        flash('Invalid email or password.')
    return render_template('login.html')

@app.route('/logout')
def logout(): session.clear(); return redirect(url_for('index'))

@app.route('/deposit', methods=['GET','POST'])
@login_required
def deposit():
    if request.method=='POST':
        f=request.files.get('file'); required=['title','authors','abstract','keywords','faculty','department','output_type','year','access_level']
        if any(not request.form.get(x,'').strip() for x in required): flash('Please complete all required fields.'); return render_template('deposit.html')
        year=request.form['year']
        if not year.isdigit() or not 1900 <= int(year) <= datetime.utcnow().year+1: flash('Enter a valid year.'); return render_template('deposit.html')
        stored=None
        if f and f.filename:
            ext=f.filename.rsplit('.',1)[-1].lower() if '.' in f.filename else ''
            if ext not in ALLOWED_EXT: flash('Allowed files: PDF, DOC, DOCX, TXT.'); return render_template('deposit.html')
            stored=uuid.uuid4().hex+'.'+ext; f.save(os.path.join(UPLOADS,stored))
        u=current_user(); conn=db()
        add_output(conn,request.form['title'].strip(),request.form['authors'].strip(),request.form['abstract'].strip(),request.form['keywords'].strip(),request.form['faculty'],request.form['department'].strip(),request.form['output_type'],int(year),stored,request.form['access_level'],'pending',u['id'])
        conn.commit(); conn.close(); flash('Submission received and sent for moderator review.'); return redirect(url_for('my_outputs'))
    return render_template('deposit.html')

@app.route('/my-outputs')
@login_required
def my_outputs():
    u=current_user(); conn=db(); rows=conn.execute('SELECT * FROM output_view WHERE submitted_by=? ORDER BY id DESC',(u['id'],)).fetchall(); conn.close(); return render_template('my_outputs.html',outputs=rows)

@app.route('/admin')
@role_required('Moderator','Administrator')
def admin():
    conn=db(); pending=conn.execute('SELECT * FROM output_view WHERE status="pending" ORDER BY id DESC').fetchall()
    stats=conn.execute('SELECT (SELECT COUNT(*) FROM research_output) total, COALESCE((SELECT SUM(views) FROM usage_statistic),0) views, COALESCE((SELECT SUM(downloads) FROM usage_statistic),0) downloads, (SELECT COUNT(*) FROM submission WHERE status="pending") pending').fetchone(); conn.close(); return render_template('admin.html',pending=pending,stats=stats)

@app.route('/admin/moderate/<int:oid>', methods=['POST'])
@role_required('Moderator','Administrator')
def moderate(oid):
    action=request.form.get('action'); note=request.form.get('note','').strip(); u=current_user()
    if action not in ('approve','reject'): abort(400)
    status='approved' if action=='approve' else 'rejected'; conn=db(); conn.execute('UPDATE submission SET status=?, moderation_note=?, reviewed_by=?, reviewed_at=? WHERE output_id=?',(status,note,u['id'],datetime.utcnow().isoformat(),oid)); conn.commit(); conn.close(); flash('Submission '+status+'.'); return redirect(url_for('admin'))

@app.route('/api/outputs')
def api_outputs():
    q=request.args.get('q','').strip(); faculty=request.args.get('faculty',''); department=request.args.get('department',''); author=request.args.get('author',''); output_type=request.args.get('output_type',''); year=request.args.get('year','')
    conn=db(); where=['status="approved"']; params=[]
    if q: where.append('(title LIKE ? OR authors LIKE ? OR keywords LIKE ? OR abstract LIKE ?)'); params += [f'%{q}%']*4
    if faculty: where.append('faculty=?'); params.append(faculty)
    if department: where.append('department LIKE ?'); params.append(f'%{department}%')
    if author: where.append('authors LIKE ?'); params.append(f'%{author}%')
    if output_type: where.append('output_type=?'); params.append(output_type)
    if year.isdigit(): where.append('year=?'); params.append(int(year))
    rows=conn.execute('SELECT id,title,authors,abstract,keywords,faculty,department,output_type,year,access_level,views,downloads FROM output_view WHERE '+' AND '.join(where)+' ORDER BY year DESC,id DESC',params).fetchall(); conn.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/outputs/<int:oid>')
def api_output(oid):
    conn=db(); r=conn.execute('SELECT id,title,authors,abstract,keywords,faculty,department,output_type,year,access_level,views,downloads FROM output_view WHERE id=? AND status="approved"',(oid,)).fetchone(); conn.close()
    if not r: return jsonify({'error':'Not found'}),404
    return jsonify(dict(r))

@app.route('/api/facets')
def api_facets():
    conn=db();
    data={
      'faculties':[dict(r) for r in conn.execute('SELECT faculty,COUNT(*) count FROM output_view WHERE status="approved" GROUP BY faculty ORDER BY faculty')],
      'types':[dict(r) for r in conn.execute('SELECT output_type,COUNT(*) count FROM output_view WHERE status="approved" GROUP BY output_type ORDER BY output_type')],
      'years':[dict(r) for r in conn.execute('SELECT year,COUNT(*) count FROM output_view WHERE status="approved" GROUP BY year ORDER BY year DESC')]
    }; conn.close(); return jsonify(data)

@app.route('/api/register', methods=['POST'])
def api_register():
    data=request.get_json(silent=True) or {}; name=data.get('name','').strip(); email=data.get('email','').strip().lower(); password=data.get('password','')
    if not (email.endswith('@ui.edu.ng') or email.endswith('@dlc.ui.edu.ng')) or len(password) < 8 or not name:
        return jsonify({'error':'Valid name, UI/DLC email and 8+ character password required'}),400
    conn=db()
    try: cur=conn.execute('INSERT INTO "user"(name,email,password_hash,role_id,created_at) VALUES(?,?,?,?,?)',(name,email,hash_password(password),role_id(conn,'Contributor'),datetime.utcnow().isoformat())); conn.commit(); uid=cur.lastrowid
    except sqlite3.IntegrityError: conn.close(); return jsonify({'error':'Email already registered'}),409
    conn.close(); return jsonify({'id':uid,'message':'registered'}),201

@app.route('/oai')
def oai():
    verb=request.args.get('verb','Identify')
    if verb=='Identify': return jsonify({'repositoryName':'UI-ScholarHub','protocolVersion':'2.0','metadataPrefix':'oai_dc'})
    conn=db()
    if verb=='ListRecords':
        rows=conn.execute('SELECT id,title,authors,abstract,year,output_type FROM output_view WHERE status="approved" ORDER BY id').fetchall(); conn.close()
        return jsonify({'metadataPrefix':'oai_dc','records':[{'identifier':f'oai:ui-scholarhub:{r["id"]}','title':r['title'],'creator':r['authors'],'description':r['abstract'],'date':str(r['year']),'type':r['output_type']} for r in rows]})
    if verb=='ListSets':
        rows=conn.execute('SELECT DISTINCT faculty FROM output_view WHERE status="approved" ORDER BY faculty').fetchall(); conn.close(); return jsonify({'sets':[r['faculty'] for r in rows]})
    if verb=='ListMetadataFormats': conn.close(); return jsonify({'metadataFormats':['oai_dc']})
    if verb=='ListIdentifiers':
        rows=conn.execute('SELECT id FROM output_view WHERE status="approved" ORDER BY id').fetchall(); conn.close(); return jsonify({'identifiers':[f'oai:ui-scholarhub:{r["id"]}' for r in rows]})
    conn.close(); return jsonify({'error':'Unsupported verb in prototype'}),400

@app.route('/manifest.json')
def manifest(): return jsonify({'name':'UI-ScholarHub','short_name':'ScholarHub','start_url':'/','display':'standalone','description':'University of Ibadan research outputs repository'})

@app.errorhandler(403)
def forbidden(e): return render_template('error.html',code=403,message='You do not have permission to access this page.'),403
@app.errorhandler(404)
def not_found(e): return render_template('error.html',code=404,message='The requested resource was not found.'),404

init_db()
if __name__=='__main__': app.run(debug=True)
