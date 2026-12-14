import React, { useEffect, useState } from 'react';
import { ExternalLink, ShieldAlert } from 'lucide-react';
import { useAuth } from './context/AuthContext';
import { Navbar } from './components/Navbar';
import { Sidebar, NavTab } from './components/Sidebar';
import { Dashboard } from './pages/Dashboard';
import { Attendance } from './pages/Attendance';
import { Employees } from './pages/Employees';
import { Reports } from './pages/Reports';
import { Settings } from './pages/Settings';
import { Login } from './pages/Login';
import { BranchProvider } from './context/BranchContext';

export const App: React.FC = () => {
  const { user, loading, isSuper, botError, browserUrl } = useAuth();
  const [currentTab, setCurrentTab] = useState<NavTab>('dashboard');

  // Rolga biriktirilgan bosh sahifa: superadmin va admin — Dashboard (admin faqat o'z filiallari),
  // ko'ruvchi — Davomat jadvali
  useEffect(() => {
    if (user) setCurrentTab(user.role === 'viewer' ? 'attendance' : 'dashboard');
  }, [user?.id, user?.role]);

  if (loading) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-slate-50 dark:bg-slate-950">
        <div className="w-8 h-8 border-4 border-brand-500 border-t-transparent rounded-full animate-spin"></div>
      </div>
    );
  }

  if (!user && browserUrl) {
    return (
      <div className="min-h-screen flex items-center justify-center p-4 bg-slate-50 dark:bg-slate-950">
        <div className="w-full max-w-sm bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-6 text-center">
          <ExternalLink className="w-10 h-10 mx-auto text-brand-500" />
          <h1 className="mt-3 text-base font-bold text-slate-900 dark:text-white">Web panel brauzerda ochildi</h1>
          <p className="mt-2 text-sm text-slate-500">Bu oynani yopishingiz mumkin. Brauzer ochilmagan bo'lsa, tugmani bosing (havola 2 daqiqa amal qiladi).</p>
          <a
            href={browserUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="mt-4 inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-brand-500 text-white text-sm font-semibold hover:bg-brand-600"
          >
            <ExternalLink className="w-4 h-4" /> Brauzerda ochish
          </a>
        </div>
      </div>
    );
  }

  if (!user && botError) {
    return (
      <div className="min-h-screen flex items-center justify-center p-4 bg-slate-50 dark:bg-slate-950">
        <div className="w-full max-w-sm bg-white dark:bg-slate-900 border border-slate-200 dark:border-slate-800 rounded-2xl p-6 text-center">
          <ShieldAlert className="w-10 h-10 mx-auto text-rose-500" />
          <h1 className="mt-3 text-base font-bold text-slate-900 dark:text-white">Kirish rad etildi</h1>
          <p className="mt-2 text-sm text-slate-500">{botError}</p>
          <p className="mt-2 text-xs text-slate-400">Superadmin sizni botdagi Admin panel orqali qo'shgach, qayta oching.</p>
        </div>
      </div>
    );
  }

  if (!user) {
    return <Login />;
  }

  const renderContent = () => {
    switch (currentTab) {
      case 'dashboard':
        return <Dashboard />;
      case 'attendance':
        return <Attendance />;
      case 'employees':
        return <Employees />;
      case 'reports':
        return <Reports />;
      case 'settings':
        return isSuper ? <Settings /> : <Dashboard />;
      default:
        return <Dashboard />;
    }
  };

  return (
    <BranchProvider>
    <div className="min-h-screen flex flex-col bg-slate-50 dark:bg-slate-950">
      <Navbar />
      <div className="flex-1 flex overflow-hidden">
        <Sidebar currentTab={currentTab} onTabChange={setCurrentTab} />
        <main className="flex-1 overflow-y-auto p-4 sm:p-6 lg:p-8 max-w-7xl mx-auto w-full">
          {renderContent()}
        </main>
      </div>

      {/* Mobil pastki navigatsiya */}
      <nav className="md:hidden sticky bottom-0 z-20 border-t border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 px-3 py-2 flex justify-around text-xs">
        {[
          { id: 'dashboard' as NavTab, label: 'Bosh sahifa' },
          { id: 'attendance' as NavTab, label: 'Davomat' },
          { id: 'employees' as NavTab, label: 'Xodimlar' },
          { id: 'reports' as NavTab, label: 'Hisobot' },
        ].map((item) => (
          <button
            key={item.id}
            onClick={() => setCurrentTab(item.id)}
            className={`py-1.5 px-3 rounded-xl font-medium transition-colors ${
              currentTab === item.id
                ? 'bg-brand-500 text-white'
                : 'text-slate-600 dark:text-slate-400'
            }`}
          >
            {item.label}
          </button>
        ))}
      </nav>
    </div>
    </BranchProvider>
  );
};

export default App;
