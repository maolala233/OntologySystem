import React from 'react';
import { Drawer } from 'antd';
import type { EffectiveRule } from '../../../api/pipeline';

const sections = [
    ['隐性关系规则', '根据已有关系推导间接关联或共同对象。展开可查看所需条件。'],
    ['类型继承', '子类的实例也属于对应的父类。'],
    ['数据约束', '用于检查数据是否符合约束，不产生新的关系。'],
    ['其他有效规则', '按规则中定义的条件执行。'],
];

interface Props { rules?: EffectiveRule[]; open: boolean; onClose: () => void }

const AxiomDrawer: React.FC<Props> = ({ rules, open, onClose }) => (
    <Drawer title="公理与发现" width={720} open={open} onClose={onClose} destroyOnHidden>
        {!rules ? <div role="alert">未取得有效规则清单，请刷新页面。</div> : <>
            <div className="rounded-xl bg-indigo-50 px-5 py-4 text-indigo-950">
                有效规则与公理共 <strong className="text-xl">{rules.length}</strong> 条
                <span className="ml-3 text-sm">其中隐性关系规则 {rules.filter(r => r.group === sections[0][0]).length} 条</span>
            </div>
            {sections.map(([group, hint]) => {
                const rows = rules.filter(r => r.group === group);
                if (!rows.length) return null;
                return <section key={group} className="mt-6">
                    <h3 className="font-semibold text-slate-900">{group} · {rows.length} 条</h3>
                    <p className="mt-1 text-xs text-slate-500">{hint}</p>
                    <div className="mt-3 divide-y divide-slate-100 rounded-xl border border-slate-200">
                        {rows.map(r => <details key={r.id} className="group px-4 py-3 open:bg-slate-50">
                            <summary className="cursor-pointer break-words text-sm font-medium text-slate-800 hover:text-indigo-700">{r.name}</summary>
                            <div className="mt-2 space-y-1 break-words text-xs leading-6 text-slate-600">
                                {r.premises.map((line, i) => <div key={i}>条件 {i+1}　{line}</div>)}
                                {r.conclusion && <div className="font-medium text-indigo-700">可推导　{r.conclusion}</div>}
                                {r.basis && <p>依据　{r.basis}</p>}
                                {!r.basis && !r.conclusion && <p>{hint}</p>}
                            </div>
                        </details>)}
                    </div>
                </section>;
            })}
        </>}
    </Drawer>
);
export default AxiomDrawer;
