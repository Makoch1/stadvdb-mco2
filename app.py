from dotenv.main import os
from flask import Flask, make_response, render_template, request, redirect, url_for
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from dotenv import load_dotenv
import threading
import requests
import time

load_dotenv()

CONFIG = {
    'DB_PASSWORD': os.getenv('DB_PASSWORD'),
    'THIS_NODE': os.getenv('THIS_NODE')
}

LOAN_STATUSES = {
    'A': 'Loan finished, no problems',
    'B': 'Loan finished, have pending payments',
    'C': 'Loan Active, OK so far',
    'D': 'Loan Active, Client in Debt'
}

NODE_URLS = {
    0: "http://ccscloud.dlsu.edu.ph:60331",
    1: "http://ccscloud.dlsu.edu.ph:60332",
    2: "http://ccscloud.dlsu.edu.ph:60333"
}

app = Flask(__name__)

def get_engine():
    username = 'root'
    password = CONFIG['DB_PASSWORD']
    host = 'localhost'
    port = '3306'

    engine = create_engine(
        f"mysql+mysqldb://{username}:{password}@{host}:{port}/stadvdb_mco2"
    )

    return engine

def get_isolation_level(level_int: int):
    match level_int:
        case 1:
            return 'READ UNCOMMITTED'
        case 2:
            return 'READ COMMITTED'
        case 3:
            return 'REPEATABLE READ'
        case 4:
            return 'SERIALIZABLE'
        case _:
            return 'READ UNCOMMITTED'

def get_pair_node_details(duration: int):
    # figure out which NODES based on duration,
    if duration > 24:
        nodes = [0, 1] # 0 is > 24, 1 is all
    else:
        nodes = [2, 1] # 2 is <= 24, 1 is all

    # then figure out which one is this node's "pair" node
    load_dotenv()
    this_node = int(CONFIG['THIS_NODE'] or nodes[0])
    pair_node = nodes[0] if this_node != nodes[0] else nodes[1]

    return {
        "node": pair_node,
        "url": NODE_URLS[pair_node]
    }

@app.route('/')
def index():
    engine = get_engine()
    session = Session(bind=engine)
    isolation_level = get_isolation_level(int(request.args.get('level') or 1))
    page = int(request.args.get('page') or 1)

    with session.begin():
        session.connection(execution_options={"isolation_level": isolation_level})
        sql = text("""
            SELECT *
            FROM loans
            LIMIT 30 OFFSET :offset
        """)

        result = session.execute(sql, {'offset': (page - 1) * 30})

    return render_template("index.html", rows=result, isolation_level=(request.args.get('level') or 1) , page=page)

@app.route('/show/<id>')
def show(id):
    engine = get_engine()
    session = Session(bind=engine)
    isolation_level = get_isolation_level(int(request.args.get('level') or 1))

    with session.begin():
        session.connection(execution_options={"isolation_level": isolation_level})
        sql = text("""
            SELECT *
            FROM loans
            WHERE id = :id
        """)

        row = session.execute(sql, {"id": id})

    return render_template("show.html", row=row.first())

@app.get('/edit/<id>')
def edit(id):
    engine = get_engine()
    session = Session(bind=engine)
    isolation_level = get_isolation_level(int(request.args.get('level') or 1))

    with session.begin():
        session.connection(execution_options={"isolation_level": isolation_level})
        sql = text("""
            SELECT *
            FROM loans
            WHERE id = :id
        """)

        row = session.execute(sql, {"id": id})

    return render_template(
        "edit.html", 
        loan_statuses=LOAN_STATUSES,
        isolation_level=isolation_level, 
        row=row.first()
    )

@app.post('/edit/<id>')
def save_edit(id):
    engine = get_engine()
    session = Session(bind=engine)
    form = request.form

    isolation_level = get_isolation_level(int(form['level']))
    status_desc = LOAN_STATUSES[form['status_code']]

    with session.begin():
        session.connection(execution_options={"isolation_level": isolation_level})
        sql = text("""
            UPDATE loans
            SET amount = :amount, payments = :payments, status_code = :status_code, status_desc = :status_desc
            WHERE id = :id
        """)

        session.execute(
            sql,
            {
                "amount": form['amount'],
                "payments": form['payments'],
                "status_code": form['status_code'],
                "status_desc": status_desc,
                "id": id
            }
        )

    # try to replicate in other node
    pair_node = get_pair_node_details(int(form['duration']))
    print(pair_node)

    try: 
        res = requests.post(
            pair_node['url'] + '/replicate',
            data={
                'id': id,
                'amount': form['amount'],
                'payments': form['payments'],
                'status_code': form['status_code'],
                'status_desc': status_desc,
                'level': form['level']
            },
            timeout=20
        )

        res.raise_for_status()
    except:
        # if cant replicate, add to the missed requests table
        with session.begin():
            sql = text("""
                INSERT INTO missing_updates (loan_id, node)
                VALUES (:loan_id, :node)
            """)

            session.execute(
                sql,
                {
                    'loan_id': id,
                    'node': pair_node['node']
                }
            )

    return redirect(url_for('show', id=id))

@app.post('/replicate')
def replicate():
    engine = get_engine()
    session = Session(bind=engine)
    form = request.form

    # get the update details
    id = form['id']
    amount = form['amount']
    payments = form['payments']
    status_code = form['status_code']
    status_desc = LOAN_STATUSES[form['status_code']]
    isolation_level = get_isolation_level(int(form['level']))

    with session.begin():
        session.connection(execution_options={"isolation_level": isolation_level})
        sql = text("""
            UPDATE loans
            SET amount = :amount, payments = :payments, status_code = :status_code, status_desc = :status_desc
            WHERE id = :id
        """)

        session.execute(
            sql,
            {
                "amount": amount,
                "payments": payments,
                "status_code": status_code,
                "status_desc": status_desc,
                "id": id
            }
        )

    return make_response('', 200)

@app.get('/ping/<from_node>')
def ping(from_node):
    # get all missing updates of from_node
    engine = get_engine()
    session = Session(bind=engine)

    missing_ids = []
    loan_ids = []

    with session.begin():
        sql = text("""
            SELECT id, loan_id
            FROM missing_updates
            WHERE node = :node
        """)

        result = session.execute(sql, {'node': from_node})
        for row in result:
            missing_ids.append(row[0])

            if row[1] not in loan_ids:
                loan_ids.append(row[1])

    if len(loan_ids) == 0:
        return make_response('', 200)

    with session.begin():
        sql = text("""
            SELECT id, amount, payments, status_code, status_desc
            FROM loans
            WHERE id IN :id_list
        """)

        result = session.execute(sql, {'id_list': tuple(loan_ids)})

    # delete replicated from missing updates
    with session.begin():
        sql = text("""
            DELETE FROM
            missing_updates
            WHERE id IN :id_list
        """)

        session.execute(sql, {'id_list': tuple(missing_ids)})

    missed_updates = []
    for row in result:
        missed_updates.append({
            'id': row[0],
            'amount': row[1],
            'payments': row[2],
            'status_code': row[3],
            'status_desc': row[4]
        })

    return missed_updates

def ping_others(node: int, this_node: int):
    print(f"Pinging node #{node} from node #{this_node}")

    try:
        res = requests.get(f"{NODE_URLS[node]}/ping/{this_node}")
        missed_updates = res.json()

        engine = get_engine()
        session = Session(bind=engine)


        with session.begin():
            for update in missed_updates:
                sql = text("""
                    UPDATE loans
                    SET amount = :amount, payments = :payments, status_code = :status_code, status_desc = :status_desc
                    WHERE id = :id
                """)

                session.execute(
                    sql,
                    {
                        "amount": update['amount'],
                        "payments": update['payments'],
                        "status_code": update['status_code'],
                        "status_desc": update['status_desc'],
                        "id": update['id']
                    }
                )

        res.raise_for_status()
        print(f"Done for node #{node}")
    except:
        print(f"Failed to ping #{node}")


for node in [0, 1, 2]:
    this_node = int(CONFIG['THIS_NODE'] or 1)

    # ping others, not this node
    if node != this_node:
        ping_others(node, this_node)
