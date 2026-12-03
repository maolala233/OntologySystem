/**
 * R28 Phase 2：在线表格编辑器（少量手工调整骨架，不经过文档抽取）。
 *
 * 从当前画布还原「类 / 关系」两张表：类可改名称/父类/定义/属性，关系可改
 * 名称与 domain/range，均可增删行。保存走 import-json(replace, keep_aux=true)：
 * 替换 TBox、保留 ABox 实例与业务规则/结构映射，默认锁定。
 * 属性列用「名称:类型」简写（顿号分隔），保存时解析为 properties。
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Button, Drawer, Input, Select, Space, Switch, Table, Tabs, Tag, Tooltip } from 'antd';
import { DeleteOutlined, PlusOutlined, SaveOutlined, WarningOutlined } from '@ant-design/icons';

import { message, notifyError } from '../../../shared/feedback';
import { projectsApi } from '../../../api/projects';

interface ClassRow {
  key: number;
  label: string;
  parents: string[];
  definition: string;
  propsText: string;
  /** 原始属性对象（保留 enum_values / required / description，画布节点不带这些） */
  rawProps: any[];
}

interface RelRow {
  key: number;
  label: string;
  domain: string;
  range: string;
}

interface Props {
  open: boolean;
  projectId: number | string;
  /** 当前画布节点/边（schema classes/ops 的画布形态，作为兜底） */
  nodes: any[];
  edges: any[];
  /** 权威 schema 类/关系（优先于画布，保留属性枚举/必填等） */
  schemaClasses?: any[];
  schemaOps?: any[];
  schemaLocked?: boolean;
  onClose: () => void;
  /** 保存成功后的回调（刷新画布/项目） */
  onSaved?: () => void;
}

let _rowSeq = 1;
const nextKey = () => _rowSeq++;

const parsePropsText = (text: string) => text
  .split(/[、,，;；\n]+/)
  .map((s) => s.trim())
  .filter(Boolean)
  .map((item) => {
    const m = item.split(/[:：]/);
    const name = (m[0] || '').trim();
    const dataType = (m[1] || 'string').trim() || 'string';
    return name ? { name, data_type: dataType } : null;
  })
  .filter(Boolean) as { name: string; data_type: string }[];

/** 文本里的属性与原始属性合并：类型以文本为准，枚举/必填/描述沿用原对象 */
const mergeProps = (row: ClassRow) => parsePropsText(row.propsText).map((p) => {
  const raw = row.rawProps.find((r) => String(r?.name) === p.name);
  return raw ? { ...raw, name: p.name, data_type: p.data_type } : p;
});

const SkeletonEditorDrawer: React.FC<Props> = ({  open, projectId, nodes, edges, schemaClasses, schemaOps, schemaLocked, onClose, onSaved,
}) => {
  const [classRows, setClassRows] = useState<ClassRow[]>([]);
  const [relRows, setRelRows] = useState<RelRow[]>([]);
  const [saveLock, setSaveLock] = useState(true);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!open) return;
    if (schemaClasses && schemaClasses.length) {
      setClassRows(schemaClasses.map((c) => ({
        key: nextKey(),
        label: String(c?.label || ''),
        parents: (c?.parent_classes || (c?.parent ? [c.parent] : [])) as string[],
        definition: String(c?.definition || ''),
        propsText: (c?.properties || [])
          .map((p: any) => `${p.name}:${p.data_type || 'string'}`).join('、'),
        rawProps: (c?.properties || []) as any[],
      })));
    } else {
      const clsNodes = (nodes || []).filter(
        (n) => String(n?.data?.type) === 'Class' || String(n?.data?.type) === 'owl:Class');
      const labelById = new Map<string, string>(
        clsNodes.map((n) => [String(n.id), String(n?.data?.label || '')]));
      const parents = new Map<string, string[]>();
      (edges || []).forEach((e) => {
        const rel = String(e?.data?.relation || '');
        if (rel !== 'subclass_of' && rel !== 'subClassOf') return;
        const child = labelById.get(String(e.source));
        const parent = labelById.get(String(e.target));
        if (!child || !parent) return;
        parents.set(child, [...(parents.get(child) || []), parent]);
      });
      setClassRows(clsNodes.map((n) => {
        const raw = Object.entries(n?.data?.properties || {})
          .filter(([k]) => !!k)
          .map(([k, v]) => ({ name: k, data_type: String(v || 'string') }));
        return {
          key: nextKey(),
          label: String(n?.data?.label || ''),
          parents: parents.get(String(n?.data?.label || '')) || [],
          definition: String(n?.data?.definition || ''),
          propsText: raw.map((p) => `${p.name}:${p.data_type}`).join('、'),
          rawProps: raw,
        };
      }));
    }
    if (schemaOps && schemaOps.length) {
      setRelRows(schemaOps.map((o) => ({
        key: nextKey(),
        label: String(o?.label || ''),
        domain: String(o?.domain || ''),
        range: String(o?.range || ''),
      })));
    } else {
      setRelRows((edges || [])
        .filter((e) => String(e?.data?.type) === 'ObjectProperty')
        .map((e) => ({
          key: nextKey(),
          label: String(e?.data?.relation || e.label || ''),
          domain: String(e?.data?.domain || ''),
          range: String(e?.data?.range || ''),
        })));
    }
    setSaveLock(schemaLocked !== false);
  }, [open, nodes, edges, schemaClasses, schemaOps, schemaLocked]);

  const classOptions = useMemo(() => classRows
    .map((r) => r.label.trim())
    .filter(Boolean)
    .map((label) => ({ value: label, label })), [classRows]);

  const addClass = () => setClassRows((rows) => [
    ...rows, { key: nextKey(), label: '', parents: [], definition: '', propsText: '', rawProps: [] },
  ]);
  const addRel = () => setRelRows((rows) => [
    ...rows, { key: nextKey(), label: '', domain: '', range: '' },
  ]);

  const updateClass = (key: number, patch: Partial<ClassRow>) => setClassRows(
    (rows) => rows.map((r) => (r.key === key ? { ...r, ...patch } : r)));
  const updateRel = (key: number, patch: Partial<RelRow>) => setRelRows(
    (rows) => rows.map((r) => (r.key === key ? { ...r, ...patch } : r)));

  const save = async () => {
    const classes = classRows
      .map((r) => ({ ...r, label: r.label.trim() }))
      .filter((r) => r.label);
    const labels = new Set(classes.map((r) => r.label));
    if (!labels.size) {
      message.warning('至少保留一个类');
      return;
    }
    if (labels.size !== classes.length) {
      message.warning('类名有重复，请先合并同名行');
      return;
    }
    for (const r of classes) {
      const missing = r.parents.filter((p) => p && !labels.has(p));
      if (missing.length) {
        message.warning(`类「${r.label}」的父类「${missing.join('、')}」不在类清单中`);
        return;
      }
    }
    const relations = relRows
      .map((r) => ({ ...r, label: r.label.trim() }))
      .filter((r) => r.label);
    for (const r of relations) {
      if (!labels.has(r.domain) || !labels.has(r.range)) {
        message.warning(`关系「${r.label}」的起点/终点类不在类清单中`);
        return;
      }
    }
    setSaving(true);
    try {
      const r = await projectsApi.importSchemaJson(Number(projectId), {
        schema: {
          classes: classes.map((c) => ({
            label: c.label,
            definition: c.definition.trim(),
            parent_classes: c.parents.filter(Boolean),
            aliases: [],
            properties: mergeProps(c),
          })),
          object_properties: relations.map((x) => ({
            label: x.label, domain: x.domain, range: x.range,
          })),
          datatype_properties: [],
        },
        mode: 'replace',
        lock: saveLock,
        force: true, // 在线编辑是用户显式改骨架，等价于确认覆盖
        keep_aux: true, // 不清业务规则/结构映射
      });
      message.success(`骨架已保存：${r.classes} 类 / ${r.relations} 关系`
        + (r.locked ? '（已锁定）' : ''));
      onSaved?.();
      onClose();
    } catch (e: any) {
      notifyError(e, '骨架保存失败');
    } finally {
      setSaving(false);
    }
  };

  const classColumns = [
    {
      title: '类名', dataIndex: 'label', width: 150,
      render: (_: any, row: ClassRow) => (
        <Input size="small" value={row.label} placeholder="如 合同"
               onChange={(e) => updateClass(row.key, { label: e.target.value })} />
      ),
    },
    {
      title: '父类', dataIndex: 'parents', width: 200,
      render: (_: any, row: ClassRow) => (
        <Select size="small" mode="multiple" allowClear style={{ width: '100%' }}
                placeholder="可留空"
                value={row.parents}
                options={classOptions.filter((o) => o.value !== row.label)}
                onChange={(v) => updateClass(row.key, { parents: v })} />
      ),
    },
    {
      title: '定义', dataIndex: 'definition',
      render: (_: any, row: ClassRow) => (
        <Input size="small" value={row.definition} placeholder="这个类是什么"
               onChange={(e) => updateClass(row.key, { definition: e.target.value })} />
      ),
    },
    {
      title: <Tooltip title="格式：属性名:类型，多个用顿号分隔。类型支持 string/integer/float/boolean/date/enum">属性</Tooltip>,
      dataIndex: 'propsText', width: 220,
      render: (_: any, row: ClassRow) => (
        <Input size="small" value={row.propsText} placeholder="金额:float、状态:enum"
               onChange={(e) => updateClass(row.key, { propsText: e.target.value })} />
      ),
    },
    {
      title: '', width: 44,
      render: (_: any, row: ClassRow) => (
        <Button type="text" size="small" danger icon={<DeleteOutlined />}
                onClick={() => setClassRows((rows) => rows.filter((x) => x.key !== row.key))} />
      ),
    },
  ];

  const relColumns = [
    {
      title: '关系名', dataIndex: 'label', width: 160,
      render: (_: any, row: RelRow) => (
        <Input size="small" value={row.label} placeholder="如 签订"
               onChange={(e) => updateRel(row.key, { label: e.target.value })} />
      ),
    },
    {
      title: '起点类 (domain)', dataIndex: 'domain', width: 190,
      render: (_: any, row: RelRow) => (
        <Select size="small" showSearch style={{ width: '100%' }} placeholder="选择类"
                value={row.domain || undefined} options={classOptions}
                onChange={(v) => updateRel(row.key, { domain: v })} />
      ),
    },
    {
      title: '终点类 (range)', dataIndex: 'range', width: 190,
      render: (_: any, row: RelRow) => (
        <Select size="small" showSearch style={{ width: '100%' }} placeholder="选择类"
                value={row.range || undefined} options={classOptions}
                onChange={(v) => updateRel(row.key, { range: v })} />
      ),
    },
    {
      title: '', width: 44,
      render: (_: any, row: RelRow) => (
        <Button type="text" size="small" danger icon={<DeleteOutlined />}
                onClick={() => setRelRows((rows) => rows.filter((x) => x.key !== row.key))} />
      ),
    },
  ];

  return (
    <Drawer
      title="在线编辑骨架"
      width={860}
      open={open}
      onClose={onClose}
      extra={(
        <Space>
          <Tag color={saveLock ? 'gold' : 'default'} style={{ marginInlineEnd: 0 }}>
            {saveLock ? '保存后锁定' : '保存后不锁定'}
          </Tag>
          <Switch checked={saveLock} onChange={setSaveLock} />
          <Button type="primary" icon={<SaveOutlined />} loading={saving} onClick={save}>
            保存骨架
          </Button>
        </Space>
      )}
    >
      <div className="mb-3 flex items-start gap-2 rounded-[8px] px-3 py-2 text-xs"
           style={{ background: 'rgba(242,185,80,0.10)', color: '#8A6A1F' }}>
        <WarningOutlined className="mt-[2px]" />
        <span>
          保存会用下表替换当前骨架（TBox），已有实例、业务规则与结构映射保留；
          删掉的类会连带移除其关系。锁定后构建不再重抽/合并，实例严格按此骨架生成。
          {schemaLocked ? '（当前骨架已锁定，保存即视为确认修改）' : ''}
        </span>
      </div>
      <Tabs
        items={[
          {
            key: 'classes',
            label: `类（${classRows.filter((r) => r.label.trim()).length}）`,
            children: (
              <>
                <Table size="small" rowKey="key" pagination={false}
                       dataSource={classRows} columns={classColumns as any}
                       scroll={{ y: 420, x: 760 }} />
                <Button className="mt-2" type="dashed" icon={<PlusOutlined />} onClick={addClass}>
                  添加类
                </Button>
              </>
            ),
          },
          {
            key: 'relations',
            label: `关系（${relRows.filter((r) => r.label.trim()).length}）`,
            children: (
              <>
                <Table size="small" rowKey="key" pagination={false}
                       dataSource={relRows} columns={relColumns as any}
                       scroll={{ y: 420, x: 640 }} />
                <Button className="mt-2" type="dashed" icon={<PlusOutlined />} onClick={addRel}>
                  添加关系
                </Button>
              </>
            ),
          },
        ]}
      />
    </Drawer>
  );
};

export default SkeletonEditorDrawer;
