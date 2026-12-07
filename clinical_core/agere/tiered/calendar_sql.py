"""Bind day offsets on proven ISO date columns before a model query reaches SQLite."""
from datetime import date
import re
import sqlite3

from sqlglot import exp
from sqlglot.errors import OptimizeError
from sqlglot.optimizer.scope import Scope, traverse_scope

from . import governed


def bind(sql, db):
    # SQLite converts an ISO text date to its year in arithmetic. Change only
    # a literal day offset used as a date boundary, with proven source lineage.
    if not isinstance(sql,str) or not re.search(r'[+-]\s*\d+',sql):
        return sql
    tree=governed._sql_tree(sql)
    if not isinstance(tree,exp.Query):
        return sql
    definitions={}
    replacements={}
    def is_date(expr,scope,depth=0):
        if depth>12:return False
        if isinstance(expr,(exp.Alias,exp.Paren,exp.Min,exp.Max)):
            return is_date(expr.this,scope,depth+1)
        if isinstance(expr,exp.Date):return True
        if isinstance(expr,exp.Literal) and expr.is_string:
            try:return date.fromisoformat(expr.this).isoformat()==expr.this
            except ValueError:return False
        if not isinstance(expr,exp.Column):return False
        sources=scope.sources
        source=sources.get(expr.table) if expr.table else next(iter(sources.values())) if len(sources)==1 else None
        if isinstance(source,Scope):
            matches=[e for e in source.expression.selects if e.alias_or_name.casefold()==expr.name.casefold()]
            return len(matches)==1 and is_date(matches[0],source,depth+1)
        if not isinstance(source,exp.Table) or not re.fullmatch(r'[a-z_]\w*',source.name,re.I):return False
        if source.name not in definitions:
            definitions[source.name]={r[1].lower():r[2].upper() for r in db.execute('PRAGMA table_info("'+source.name+'")')}
        return (expr.name.lower().endswith(('_date','_day')) or expr.name.lower() in ('service_from','service_to','supply_end')) and definitions[source.name].get(expr.name.lower()) in ('TEXT','DATE')
    try:
        for scope in traverse_scope(tree):
            for node in scope.find_all(exp.Sub,exp.Add):
                scalar,offset=node.this,node.expression
                if not isinstance(scalar,exp.Column) or not isinstance(offset,exp.Literal) or offset.is_string or not offset.this.isdigit():
                    continue
                cmp=node.parent
                if isinstance(cmp,exp.Between):other=cmp.this
                elif isinstance(cmp,(exp.LT,exp.GT,exp.LTE,exp.GTE,exp.EQ)):
                    other=cmp.this if cmp.expression is node else cmp.expression
                else:continue
                if not is_date(scalar,scope) or not is_date(other,scope):continue
                identifiers=list(scalar.parts)
                if not identifiers or any('start' not in i.meta or 'end' not in i.meta for i in identifiers) or 'end' not in offset.meta:continue
                start=identifiers[0].meta['start'];end=offset.meta['end']+1;column_end=identifiers[-1].meta['end']+1
                op='-' if isinstance(node,exp.Sub) else '+'
                if not re.fullmatch(r'\s*'+re.escape(op)+r'\s*\d+',sql[column_end:end]):continue
                replacements[start]=(end,"date("+sql[start:column_end]+", '"+op+offset.this+" days')")
    except (OptimizeError,sqlite3.DatabaseError):
        return sql
    for start,(end,value) in sorted(replacements.items(),reverse=True):
        sql=sql[:start]+value+sql[end:]
    return sql

