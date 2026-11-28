import { Logger, ValidationPipe } from '@nestjs/common';
import { NestFactory } from '@nestjs/core';
import { NestExpressApplication } from '@nestjs/platform-express';
import cookieParser from 'cookie-parser';
import { mkdirSync } from 'fs';
import helmet from 'helmet';
import { AppModule } from './app.module';
import { dossierUploads } from './exams/exams.service';

async function bootstrap() {
  mkdirSync(dossierUploads(), { recursive: true });
  const app = await NestFactory.create<NestExpressApplication>(AppModule);
  app.set('trust proxy', 1);
  app.setGlobalPrefix('api');
  app.use(helmet());
  app.use(cookieParser());
  app.enableCors({
    origin: (process.env.FRONTEND_URL || 'http://localhost:3000').split(','),
    credentials: true,
  });
  app.useGlobalPipes(new ValidationPipe({ whitelist: true, forbidNonWhitelisted: true, transform: true }));
  app.enableShutdownHooks();
  const port = Number(process.env.PORT || 4000);
  const serveur = await app.listen(port);
  // Le proxy Next.js réutilise ses connexions : si Node les ferme d'abord (5 s par défaut),
  // la requête suivante part sur une connexion morte → « socket hang up » et erreur 500
  serveur.keepAliveTimeout = 65_000;
  serveur.headersTimeout = 66_000;
  Logger.log(`API MedVision prête sur http://localhost:${port}/api`, 'Bootstrap');
}
bootstrap();
