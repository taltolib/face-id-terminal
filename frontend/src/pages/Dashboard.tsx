import React from 'react';
import { useQuery } from '@tanstack/react-query';
import { Users, Clock, AlertTriangle, CheckCircle2, Award, Flame, Building2, Hourglass } from 'lucide-react';
import { api } from '../api/client';
import { useBranch } from '../context/BranchContext';
import { KPICard } from '../components/KPICard';
import { RecentEventsStream } from '../components/RecentEventsStream';
import { TrendChart } from '../components/charts/TrendChart';
import { HistogramChart } from '../components/charts/HistogramChart';
import { HeatmapChart } from '../components/charts/HeatmapChart';

interface BranchStats {
  branch: string;
  total_employees: number;
  present: number;
  on_time: number;
  late: number;
  absent: number;
  pending: number;
  leave: number;
  on_time_percentage: number;
}

const BranchCard: React.FC<{ s: BranchStats; active: boolean; onClick: () => void }> = ({ s, active, onClick }) => {
  const pct = s.total_employees ? Math.round((s.present / s.total_employees) * 100) : 0;
  return (
    <button
      onClick={onClick}
      aria-pressed={active}
      className={`text-left p-4 rounded-2xl border transition-all ${
        active
          ? 'border-brand-500 ring-2 ring-brand-500/30 bg-white dark:bg-slate-900'
          : 'border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 hover:border-brand-300 dark:hover:border-brand-700'
      }`}
    >
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-2 text-sm font-bold text-slate-900 dark:text-white truncate">
          <Building2 className="w-4 h-4 text-brand-500 shrink-0" />
          {s.branch}
        </span>
        <span className="text-xs text-slate-400 shrink-0">{s.total_employees} xodim</span>
      </div>
      <div className="mt-3 flex items-baseline gap-1.5">
        <span className="text-2xl font-extrabold text-slate-900 dark:text-white tabular-nums">{s.present}</span>
        <span className="text-sm text-slate-400 tabular-nums">/ {s.total_employees} keldi</span>
      </div>
      <div className="mt-2 h-1.5 rounded-full bg-slate-100 dark:bg-slate-800 overflow-hidden">
        <div className="h-full bg-emerald-500 rounded-full" style={{ width: `${pct}%` }} />
      </div>
      <div className="mt-3 flex items-center justify-between gap-2 text-[11px] whitespace-nowrap">
        <span className="text-amber-600 dark:text-amber-400 font-semibold tabular-nums">{s.late} kech</span>
        <span className="text-rose-600 dark:text-rose-400 font-semibold tabular-nums">{s.absent} kelmadi</span>
        <span className="text-slate-500 tabular-nums">{s.on_time_percentage}% vaqtida</span>
      </div>
    </button>
  );
};

export const Dashboard: React.FC = () => {
  const { branch, setBranch, branchParam } = useBranch();

  // Barcha filiallar bitta so'rovda; har 60 soniyada (tab ko'rinmasa to'xtaydi)
  const { data: overview } = useQuery({
    queryKey: ['branchOverview'],
    queryFn: async () => (await api.get('/stats/branches')).data,
    refetchInterval: 60000,
  });

  const { data: recentEvents } = useQuery({
    queryKey: ['recentEvents', branch],
    queryFn: async () => (await api.get(`/events/recent?limit=20${branchParam}`)).data,
    refetchInterval: 60000,
  });

  // Grafiklar sekin o'zgaradi — 4 ta so'rov o'rniga bitta, 5 daqiqada bir
  const { data: charts } = useQuery({
    queryKey: ['charts', branch],
    queryFn: async () => (await api.get(`/stats/charts?days=30${branchParam}`)).data,
    refetchInterval: 300000,
    staleTime: 240000,
  });

  const branchStats: BranchStats[] = overview?.branches || [];
  const current: BranchStats | undefined = branch
    ? branchStats.find((b) => b.branch === branch)
    : overview?.total;
  const ranking = charts?.ranking;
  const scopeLabel = branch || overview?.total?.branch || 'Barcha filiallar';
  const noBranches = overview && branchStats.length === 0;

  if (noBranches) {
    return (
      <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-8 text-center">
        <Building2 className="w-8 h-8 mx-auto text-slate-300" />
        <h2 className="mt-3 text-base font-bold text-slate-900 dark:text-white">Sizga hali filial biriktirilmagan</h2>
        <p className="mt-1 text-sm text-slate-500">Superadmin Sozlamalar yoki Telegram bot orqali filial biriktirgach, ma'lumotlar shu yerda ko'rinadi.</p>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      {/* 0. Filiallar kesimida bugungi holat */}
      <section aria-label="Filiallar">
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-base font-bold text-slate-900 dark:text-white">Filiallar — bugun</h2>
          {branch && (
            <button onClick={() => setBranch('')} className="text-xs font-semibold text-brand-600 dark:text-brand-400 hover:underline">
              Barcha filiallarni ko'rsatish
            </button>
          )}
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3">
          {branchStats.map((s) => (
            <BranchCard key={s.branch} s={s} active={s.branch === branch} onClick={() => setBranch(s.branch === branch ? '' : s.branch)} />
          ))}
        </div>
      </section>

      {/* 1. KPI Kartalar (tanlangan filial yoki jami) */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-4">
        <KPICard
          title="Bugun kelganlar"
          value={current?.present ?? '-'}
          subtext={`${scopeLabel}: ${current?.total_employees ?? '-'} xodim`}
          icon={Users}
          color="emerald"
        />
        <KPICard
          title="Vaqtida kelish"
          value={`${current?.on_time_percentage ?? 0}%`}
          subtext={`${current?.on_time ?? 0} kishi o'z vaqtida`}
          icon={CheckCircle2}
          color="indigo"
        />
        <KPICard title="Kech qolganlar" value={current?.late ?? '-'} subtext="Bugungi kechikishlar" icon={AlertTriangle} color="amber" />
        <KPICard title="Kelmaganlar" value={current?.absent ?? '-'} subtext="Ish vaqti boshlangan, kelmagan" icon={Clock} color="rose" />
        <KPICard title="Kutilmoqda" value={current?.pending ?? '-'} subtext="Ish vaqti hali boshlanmagan" icon={Hourglass} color="blue" />
      </div>

      {/* 2. Jonli lenta va Trend grafigi */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
        <div className="lg:col-span-5 bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-5 shadow-sm">
          <div className="flex items-center justify-between mb-4">
            <div>
              <h2 className="text-base font-bold text-slate-900 dark:text-white flex items-center gap-2">
                <span className="w-2.5 h-2.5 rounded-full bg-emerald-500"></span>
                Oxirgi o'tishlar
              </h2>
              <p className="text-xs text-slate-500">{scopeLabel} • oxirgi 20 ta</p>
            </div>
            <span className="text-xs text-slate-400 font-medium">Har daqiqada yangilanadi</span>
          </div>
          <RecentEventsStream events={recentEvents || []} showBranch={!branch} />
        </div>

        <div className="lg:col-span-7 bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-5 shadow-sm">
          <TrendChart data={charts?.trend || []} />
        </div>
      </div>

      {/* 3. Reyting */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        <RankingList
          title="Eng ko'p kechikkanlar"
          subtitle="Oxirgi 30 kun, jami daqiqalar"
          icon={<Flame className="w-5 h-5 text-amber-500" />}
          items={ranking?.most_late || []}
          showBranch={!branch}
          value={(e) => (
            <>
              <span className="font-bold text-amber-600 dark:text-amber-400 tabular-nums">{e.total_late_minutes} daq</span>
              <p className="text-[11px] text-slate-400">{e.late_days} kun</p>
            </>
          )}
          empty="Kechikkanlar topilmadi"
        />
        <RankingList
          title="Eng intizomli xodimlar"
          subtitle="Vaqtida kelgan kunlar soni"
          icon={<Award className="w-5 h-5 text-indigo-500" />}
          items={ranking?.most_punctual || []}
          showBranch={!branch}
          value={(e) => (
            <>
              <span className="font-bold text-emerald-600 dark:text-emerald-400 tabular-nums">{e.on_time_days} kun</span>
              <p className="text-[11px] text-slate-400">vaqtida kelgan</p>
            </>
          )}
          empty="Ma'lumot topilmadi"
        />
      </div>

      {/* 4. Gistogramma va Issiqlik xaritasi */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-5 shadow-sm">
          <HistogramChart data={charts?.histogram || []} />
        </div>
        <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-5 shadow-sm">
          <HeatmapChart data={charts?.heatmap || []} />
        </div>
      </div>
    </div>
  );
};

const RankingList: React.FC<{
  title: string;
  subtitle: string;
  icon: React.ReactNode;
  items: any[];
  showBranch: boolean;
  value: (e: any) => React.ReactNode;
  empty: string;
}> = ({ title, subtitle, icon, items, showBranch, value, empty }) => (
  <div className="bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-5 shadow-sm">
    <div className="flex items-center gap-2 mb-4">
      {icon}
      <div>
        <h3 className="text-base font-bold text-slate-900 dark:text-white">{title}</h3>
        <p className="text-xs text-slate-500">{subtitle}</p>
      </div>
    </div>
    <div className="divide-y divide-slate-100 dark:divide-slate-800/80">
      {items.length > 0 ? (
        items.map((emp: any, idx: number) => (
          <div key={emp.emp_no} className="py-2.5 flex items-center justify-between text-sm">
            <div className="flex items-center gap-3 min-w-0">
              <span className="w-6 text-center text-xs font-bold text-slate-400">{idx + 1}</span>
              <div className="min-w-0">
                <p className="font-semibold text-slate-800 dark:text-slate-200 truncate">{emp.name}</p>
                <p className="text-xs text-slate-400 truncate">
                  {showBranch ? emp.branch : emp.department || 'Bo\'lim ko\'rsatilmagan'}
                </p>
              </div>
            </div>
            <div className="text-right shrink-0">{value(emp)}</div>
          </div>
        ))
      ) : (
        <p className="py-6 text-center text-sm text-slate-400">{empty}</p>
      )}
    </div>
  </div>
);
